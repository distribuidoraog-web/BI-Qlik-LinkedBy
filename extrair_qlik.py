"""
Extrai TODAS as tabelas dos apps Qlik Cloud (LinkedBy) para Parquet, para o Power BI ler.

Uso:
    python extrair_qlik.py              -> automático: DIÁRIO (COMPLETO só se nunca rodou)
    python extrair_qlik.py --completo   -> tudo, todos os meses (refaz o histórico)
    python extrair_qlik.py --diario     -> tabelas pequenas inteiras + só o MÊS ATUAL das tabelas grandes
                                           (até o dia 5 também o mês anterior); meses antigos ficam travados
    python extrair_qlik.py --completo Vendas.Cliente Vendas.Produto   -> só essas tabelas

Chave da API: api_credencial.txt (mesma pasta). Para trocar, cole a chave nova nesse arquivo.
Saída (pasta DESTINO):
    <App>_<Tabela>.parquet          tabelas inteiras
    <App>_<Tabela>\\AAAA-MM.parquet  tabelas grandes, um arquivo por mês (campo em PARTICAO)
    _catalogo.json                  campos, tipos, chaves e data da última atualização
"""
import datetime as dt, json, multiprocessing as mp, os, re, shutil, sys, threading, time, traceback
import pyarrow as pa, pyarrow.parquet as pq

PASTA = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PASTA)
from qlik_engine import QlikApp  # noqa: E402

APPS = {
    "Vendas": "837af99f-8c70-4dc5-a577-f2b67692af12",
    "Financeiro": "64f28706-a651-4638-a149-f8626f58c37f",
}
# na nuvem o vigia extrai só os apps que tiveram recarga nova (QLIK_APPS=Vendas,Financeiro)
if os.environ.get("QLIK_APPS"):
    APPS = {k: v for k, v in APPS.items() if k in os.environ["QLIK_APPS"].split(",")}
# tabelas grandes: divididas por mês deste campo de data
PARTICAO = {
    "Vendas.Processos": "Ped Data",
    "Vendas.Comodato": "xMesComod",
    "Vendas.Estoque": "DtEst",
    "Vendas.CustoDiaEstoque": "Data_CMV",
    "Vendas.Pesquisa": "Prod Data Coleta",
    "Vendas.ContasReceber": "Data_Emissao_CR",
    "Financeiro.Titulos": "Data_Emissao",
}
# Histórico TRAVADO: no modo diário só o mês atual das tabelas grandes é baixado de novo;
# os meses anteriores ficam como estão (nunca são apagados, mesmo que saiam do Qlik).
# Nos primeiros DIAS_FECHAMENTO dias do mês o mês anterior também é baixado, para fechar
# as vendas dos últimos dias dele; depois disso ele trava.
# Cobrança: baixadas INTEIRAS todo dia (baixas/pagamentos de títulos antigos precisam aparecer)
SEMPRE_INTEIRA = {"Vendas.ContasReceber", "Financeiro.Titulos"}
# tabelas que NÃO são extraídas (pedido do usuário em 02/12/2026: estoque fica de fora por enquanto)
EXCLUIR = {"Vendas.Estoque"}
DIAS_FECHAMENTO = 5
# campo de contagem forçado: tabela com 1 linha totalmente vazia no Qlik (nenhum campo "cheio"),
# mas este campo está preenchido em todas as linhas com dado -> conta as linhas repetidas
CONTAGEM = {"Vendas.ptt": "DataPtt"}

DESTINO = os.environ.get("QLIK_DESTINO") or os.path.join(
    os.path.expanduser("~"), "OneDrive - DISTRIBUIDORA OG",
    "BASE DE DADOS BI - Documentos", "00 - Base de Dados - OG", "Qlik LinkedBy")
TRAB = os.path.join(PASTA, "trabalho")
LOG = os.path.join(PASTA, "log_extracao.txt")
CELULAS = 10000
PROCESSOS = 8
EPOCH = 25569  # 01/01/1970 no calendário do Qlik


def log(msg):
    linha = f"{dt.datetime.now():%d/%m/%Y %H:%M:%S} {msg}"
    print(linha, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(linha + "\n")


def nome_arquivo(s):
    return re.sub(r"[^\w\-]+", "_", s, flags=re.UNICODE).strip("_")


def qdata(n):
    return dt.date(1970, 1, 1) + dt.timedelta(days=int(n) - EPOCH)


# ---------------- tipos ----------------
ARROW = {"texto": pa.string(), "inteiro": pa.int64(), "decimal": pa.float64(),
         "data": pa.date32(), "datahora": pa.timestamp("ms")}


def valores_campo(app, campo, n=3000):
    lo = {"qInfo": {"qType": "lo"}, "qListObjectDef": {
        "qDef": {"qFieldDefs": [campo], "qSortCriterias": [{"qSortByLoadOrder": 1}]},
        "qInitialDataFetch": [{"qTop": 0, "qLeft": 0, "qWidth": 1, "qHeight": n}]}}
    r = app.call(app.doc, "CreateSessionObject", [lo])
    h, qid = r["qReturn"]["qHandle"], r["qReturn"]["qGenericId"]
    lay = app.call(h, "GetLayout")["qLayout"]["qListObject"]
    vals = [row[0] for p in lay["qDataPages"] for row in p["qMatrix"]]
    tot = lay["qSize"]["qcy"]
    while len(vals) < tot:
        pg = app.call(h, "GetListObjectData", ["/qListObjectDef", [{"qTop": len(vals), "qLeft": 0, "qWidth": 1, "qHeight": 10000}]])
        novos = [row[0] for row in pg["qDataPages"][0]["qMatrix"]]
        if not novos:
            break
        vals += novos
    app.call(app.doc, "DestroySessionObject", [qid])
    return vals


def tipo_campo(app, campo, tags):
    t = set(tags or [])
    if "$text" in t or "$numeric" not in t:
        return "texto"
    if "$date" in t and "$integer" in t:
        return "data"
    if "$timestamp" in t or "$date" in t:
        return "datahora"
    # numérico: códigos com zero à esquerda (ex.: '0136') continuam texto
    for v in valores_campo(app, campo, 3000):
        if re.fullmatch(r"0\d+", v.get("qText") or ""):
            return "texto"
    # sempre decimal: a etiqueta $integer do Qlik não é confiável (cortava centavos)
    return "decimal"


def conv(c, tipo):
    if c.get("qIsNull") or c.get("qElemNumber") == -2:
        return None
    if tipo == "texto":
        return c.get("qText", "")  # o Qlik omite qText quando o valor é texto em branco ("")
    n = c.get("qNum")
    if not isinstance(n, (int, float)):
        return None
    if tipo == "inteiro":
        return int(n)
    if tipo == "decimal":
        return float(n)
    if tipo == "data":
        return int(n) - EPOCH
    return int(round((n - EPOCH) * 86400000))


# ---------------- trabalho de cada processo ----------------
_conexoes = {}


def conexao(app_id):
    if app_id not in _conexoes:
        _conexoes[app_id] = QlikApp(app_id)
    return _conexoes[app_id]


def executar(job):
    """job: dict(app_id, tabela, campos, tipos, chaves, arquivo, campo_part, datas)"""
    for tentativa in range(4):
        try:
            app = conexao(job["app_id"])
            app.call(app.doc, "ClearAll", [False])
            if job.get("datas"):
                f = app.call(app.doc, "GetField", [job["campo_part"]])["qReturn"]["qHandle"]
                app.call(f, "SelectValues", [[{"qIsNumeric": True, "qNumber": d} for d in job["datas"]], False, False])
            campos, tipos = job["campos"], job["tipos"]
            # o cubo devolve combinações únicas; a contagem diz quantas vezes a linha existe na tabela
            cont = job.get("campo_contagem")
            medidas = [{"qDef": {"qDef": f"Count([{cont}])"}}] if cont else []
            hc = {"qInfo": {"qType": "extr"}, "qHyperCubeDef": {
                "qDimensions": [{"qDef": {"qFieldDefs": [c]}, "qNullSuppression": False} for c in campos],
                "qMeasures": medidas,
                "qSuppressMissing": True, "qSuppressZero": False, "qMode": "S"}}
            r = app.call(app.doc, "CreateSessionObject", [hc])
            h, qid = r["qReturn"]["qHandle"], r["qReturn"]["qGenericId"]
            total = app.call(h, "GetLayout")["qLayout"]["qHyperCube"]["qSize"]["qcy"]
            ini, fim = job.get("faixa", (0, total))
            if job.get("faixa") and total != job["total_cubo"]:
                raise RuntimeError(f"o cubo mudou de tamanho ({job['total_cubo']} -> {total}); o app foi recarregado")
            fim = min(fim, total)
            w = len(campos)
            wt = w + len(medidas)
            alt = max(1, CELULAS // wt)
            schema = pa.schema([(c, ARROW[tipos[c]]) for c in campos])
            nao_chave = [i for i, c in enumerate(campos) if c not in job["chaves"]] or list(range(w))
            tmp = job["arquivo"] + ".tmp"
            os.makedirs(os.path.dirname(tmp), exist_ok=True)
            cols = [[] for _ in campos]
            linhas = 0

            def gravar(wr, cols):
                wr.write_table(pa.Table.from_arrays(
                    [pa.array(cols[j], ARROW[tipos[campos[j]]]) for j in range(w)], schema=schema))
            with pq.ParquetWriter(tmp, schema, compression="zstd") as wr:
                pos = ini
                while pos < fim:
                    pg = app.call(h, "GetHyperCubeData", ["/qHyperCubeDef",
                                  [{"qTop": pos, "qLeft": 0, "qWidth": wt, "qHeight": min(alt, fim - pos)}]])
                    mat = pg["qDataPages"][0]["qMatrix"]
                    if not mat:
                        break
                    for row in mat:
                        # linha "fantasma" do modelo associativo (só chaves preenchidas)
                        if all(row[i].get("qIsNull") or row[i].get("qElemNumber") == -2 for i in nao_chave):
                            continue
                        vezes = 1
                        if medidas:
                            n = row[w].get("qNum")
                            vezes = int(n) if isinstance(n, (int, float)) and n >= 1 else 1
                        for j in range(w):
                            v = conv(row[j], tipos[campos[j]])
                            if vezes == 1:
                                cols[j].append(v)
                            else:
                                cols[j].extend([v] * vezes)
                    pos += len(mat)
                    if len(cols[0]) >= 100000:
                        gravar(wr, cols)
                        linhas += len(cols[0])
                        cols = [[] for _ in campos]
                if cols[0]:
                    gravar(wr, cols)
                    linhas += len(cols[0])
            app.call(app.doc, "DestroySessionObject", [qid])
            os.replace(tmp, job["arquivo"])
            return {"ok": True, "id": job["id"], "linhas": linhas}
        except Exception as e:
            erro = f"{type(e).__name__}: {e}"
            try:
                _conexoes.pop(job["app_id"]).close()
            except Exception:
                pass
            time.sleep(5 * (tentativa + 1))
    return {"ok": False, "id": job["id"], "erro": erro}


# ---------------- planejamento ----------------
def planejar(modo, filtro):
    """Monta a lista de trabalhos e o catálogo (campos/tipos/chaves)."""
    jobs, cat = [], {}
    hoje = dt.date.today()
    lim = hoje.replace(day=1)  # só o mês atual
    if hoje.day <= DIAS_FECHAMENTO:
        lim = (lim - dt.timedelta(days=1)).replace(day=1)  # + mês anterior, para fechá-lo
    for nome_app, app_id in APPS.items():
        app = QlikApp(app_id)
        r = app.call(app.doc, "GetTablesAndKeys",
                     [{"qcx": 1000, "qcy": 1000}, {"qcx": 0, "qcy": 0}, 30, True, False])
        for t in r["qtr"]:
            chave = f"{nome_app}.{t['qName']}"
            if (filtro and chave not in filtro) or chave in EXCLUIR:
                continue
            base = f"{nome_app}_{nome_arquivo(t['qName'])}"
            campos = [f["qName"] for f in t["qFields"]]
            chaves = sorted(f["qName"] for f in t["qFields"] if "$key" in (f.get("qTags") or []))
            tipos = {f["qName"]: tipo_campo(app, f["qName"], f.get("qTags")) for f in t["qFields"]}
            info = {"tabela": base, "app": nome_app, "qlik": t["qName"], "linhas_qlik": t["qNoOfRows"],
                    "campos": tipos, "chaves": chaves, "particao": PARTICAO.get(chave)}
            cat[base] = info
            # contagem de repetidas: só com um campo desta tabela preenchido em TODAS as linhas
            nao_chaves = [f for f in t["qFields"] if "$key" not in (f.get("qTags") or [])]
            cheios = [f for f in nao_chaves if f.get("qnNonNulls", 0) == t["qNoOfRows"]]
            cont = CONTAGEM.get(chave) or (cheios[0]["qName"] if cheios else None)
            comum = {"app_id": app_id, "tabela": base, "campos": campos, "tipos": tipos, "chaves": set(chaves),
                     "campo_contagem": cont}
            nf = len(campos)
            if t["qNoOfRows"] == 0:
                # vazia: grava só o esquema
                jobs.append({**comum, "id": base, "arquivo": os.path.join(TRAB, base + ".parquet"), "vazia": True, "peso": 1})
                continue
            if chave in PARTICAO and modo == "diario" and chave not in SEMPRE_INTEIRA:
                # diário: só o mês atual (seleção no Qlik), direto para o arquivo do mês
                campo = PARTICAO[chave]
                datas = [v["qNum"] for v in valores_campo(app, campo, 10000) if isinstance(v.get("qNum"), (int, float))]
                meses = {}
                for d in datas:
                    meses.setdefault(qdata(d).strftime("%Y-%m"), []).append(d)
                # cada DIA do mês é uma parte (rodam em paralelo); depois os dias viram o arquivo do mês
                pasta_d = os.path.join(TRAB, base, "_dias")
                shutil.rmtree(pasta_d, ignore_errors=True)
                for mes, ds in sorted(meses.items()):
                    if dt.date.fromisoformat(mes + "-01") < lim:
                        continue
                    dias = {}
                    for d in ds:
                        dias.setdefault(qdata(d).isoformat(), []).append(d)
                    for dia, dd in sorted(dias.items()):
                        jobs.append({**comum, "id": f"{base}/{mes}/{dia[8:]}", "campo_part": campo, "datas": dd, "mes": mes,
                                     "arquivo": os.path.join(pasta_d, f"{dia}.parquet"),
                                     "peso": t["qNoOfRows"] * nf // 24 // max(1, len(dias))})
                continue
            # tabela inteira: o cubo completo é dividido em faixas de linhas (sem seleção = nada fica de fora)
            cont_med = [{"qDef": {"qDef": f"Count([{cont}])"}}] if cont else []
            hc = {"qInfo": {"qType": "plano"}, "qHyperCubeDef": {
                "qDimensions": [{"qDef": {"qFieldDefs": [c]}, "qNullSuppression": False} for c in campos],
                "qMeasures": cont_med, "qSuppressMissing": True, "qSuppressZero": False, "qMode": "S"}}
            ro = app.call(app.doc, "CreateSessionObject", [hc])
            total = app.call(ro["qReturn"]["qHandle"], "GetLayout")["qLayout"]["qHyperCube"]["qSize"]["qcy"]
            app.call(app.doc, "DestroySessionObject", [ro["qReturn"]["qGenericId"]])
            pasta_f = os.path.join(TRAB, base, "_faixas")
            marca = os.path.join(pasta_f, "total_cubo.txt")
            if os.path.isdir(pasta_f) and (not os.path.exists(marca) or open(marca).read().strip() != str(total)):
                shutil.rmtree(pasta_f)  # faixas de uma carga anterior com outro tamanho: descarta
            os.makedirs(pasta_f, exist_ok=True)
            open(marca, "w").write(str(total))
            passo = max(5000, 3_000_000 // nf)  # faixas menores = mais partes em paralelo
            for i, ini in enumerate(range(0, total, passo)):
                fim = min(total, ini + passo)
                jobs.append({**comum, "id": f"{base}/faixa{i:04d}", "faixa": (ini, fim), "total_cubo": total,
                             "arquivo": os.path.join(pasta_f, f"{i:04d}.parquet"),
                             "peso": (fim - ini) * nf})
        app.close()
    return jobs, cat


def montar(cat):
    """Junta as faixas: tabela comum -> 1 arquivo; tabela grande -> 1 arquivo por mês (+ sem_data)."""
    import pyarrow.compute as pc
    # diário: junta os arquivos de cada dia no arquivo do mês
    for base in cat:
        pasta_d = os.path.join(TRAB, base, "_dias")
        if not os.path.isdir(pasta_d):
            continue
        por_mes = {}
        for f in sorted(os.listdir(pasta_d)):
            if f.endswith(".parquet"):
                por_mes.setdefault(f[:7], []).append(os.path.join(pasta_d, f))
        pasta_m = os.path.join(TRAB, base, "meses")
        os.makedirs(pasta_m, exist_ok=True)
        for mes, arqs in por_mes.items():
            with pq.ParquetWriter(os.path.join(pasta_m, mes + ".parquet"), pq.read_schema(arqs[0]), compression="zstd") as w:
                for f in arqs:
                    w.write_table(pq.read_table(f))
        shutil.rmtree(pasta_d)
    for base, info in cat.items():
        pasta_f = os.path.join(TRAB, base, "_faixas")
        if not os.path.isdir(pasta_f):
            continue
        faixas = sorted(os.path.join(pasta_f, f) for f in os.listdir(pasta_f) if f.endswith(".parquet"))
        if not faixas:
            continue
        schema = pq.read_schema(faixas[0])
        if not info.get("particao"):
            with pq.ParquetWriter(os.path.join(TRAB, base + ".parquet"), schema, compression="zstd") as w:
                for f in faixas:
                    with pq.ParquetFile(f) as pf:
                        for g in range(pf.num_row_groups):
                            w.write_table(pf.read_row_group(g))
        else:
            campo = info["particao"]
            pasta_m = os.path.join(TRAB, base, "meses")
            os.makedirs(pasta_m, exist_ok=True)
            writers = {}
            try:
                for f in faixas:
                    with pq.ParquetFile(f) as pf:
                        for g in range(pf.num_row_groups):
                            t = pf.read_row_group(g)
                            col = t[campo]
                            if pa.types.is_date(col.type) or pa.types.is_timestamp(col.type):
                                mes = pc.fill_null(pc.strftime(col, format="%Y-%m"), "sem_data")
                            else:
                                mes = pa.array(["sem_data"] * t.num_rows)
                            for m in pc.unique(mes).to_pylist():
                                if m not in writers:
                                    writers[m] = pq.ParquetWriter(os.path.join(pasta_m, m + ".parquet"), schema,
                                                                  compression="zstd")
                                writers[m].write_table(t.filter(pc.equal(mes, m)))
            finally:
                for w in writers.values():
                    w.close()
        shutil.rmtree(pasta_f)


def publicar(cat, jobs_ok, modo):
    """Move os arquivos prontos de TRAB para DESTINO."""
    os.makedirs(DESTINO, exist_ok=True)
    for base, info in cat.items():
        if info.get("particao"):
            src = os.path.join(TRAB, base, "meses")
            dst = os.path.join(DESTINO, base)
            if not os.path.isdir(src):
                continue
            os.makedirs(dst, exist_ok=True)
            for f in os.listdir(src):
                if f.endswith(".parquet"):
                    os.replace(os.path.join(src, f), os.path.join(dst, f))
            # histórico travado: meses que já estão na pasta nunca são apagados
        else:
            src = os.path.join(TRAB, base + ".parquet")
            if os.path.exists(src):
                os.replace(src, os.path.join(DESTINO, base + ".parquet"))


def main():
    args = [a for a in sys.argv[1:]]
    modo = "completo" if "--completo" in args else "diario" if "--diario" in args else None
    filtro = {a for a in args if not a.startswith("--")}
    ja_rodou = os.path.exists(os.path.join(DESTINO, "_catalogo.json"))
    pendente = os.path.join(PASTA, "carga_completa_pendente")
    # uma carga completa que terminou sem falhas encerra a pendência
    if os.path.exists(pendente) and os.path.exists(LOG):
        t_pend = dt.datetime.fromtimestamp(os.path.getmtime(pendente))
        for l in open(LOG, encoding="utf-8"):
            if "=== Fim (completo)" in l and "Falhas: nenhuma" in l:
                try:
                    if dt.datetime.strptime(l[:19], "%d/%m/%Y %H:%M:%S") > t_pend:
                        os.remove(pendente)
                        break
                except ValueError:
                    pass
    if modo is None:
        # completa na primeira vez ou se a completa anterior foi interrompida (continua de onde parou)
        modo = "completo" if (not ja_rodou or os.path.exists(pendente)) else "diario"
    # trava: não deixa duas extrações rodarem juntas. O arquivo é "tocado" a cada minuto;
    # se ficar 10 min sem ser tocado (PC desligado no meio), a trava é considerada velha.
    trava = os.path.join(PASTA, "extracao.lock")
    if os.path.exists(trava) and time.time() - os.path.getmtime(trava) < 600:
        log("Outra extração está em andamento (extracao.lock). Saindo sem fazer nada.")
        sys.exit(0)
    open(trava, "w").write(str(os.getpid()))
    if modo == "completo" and not os.path.exists(pendente):
        open(pendente, "w").write(dt.datetime.now().isoformat())
    parar = threading.Event()

    def batimento():
        while not parar.wait(60):
            try:
                os.utime(trava)
            except OSError:
                pass
    threading.Thread(target=batimento, daemon=True).start()
    try:
        _executar(modo, filtro, pendente)
    finally:
        parar.set()
        os.remove(trava)


def _executar(modo, filtro, pendente):
    t0 = time.time()
    log(f"=== Início da extração ({modo}) destino: {DESTINO}")
    jobs, cat = planejar(modo, filtro)
    peso_total = sum(j["peso"] for j in jobs)
    log(f"PLANO {len(jobs)} partes, peso {peso_total}")
    for j in [j for j in jobs if j.get("vazia")]:
        schema = pa.schema([(c, ARROW[j["tipos"][c]]) for c in j["campos"]])
        os.makedirs(os.path.dirname(j["arquivo"]), exist_ok=True)
        pq.write_table(schema.empty_table(), j["arquivo"])
    pesos = {j["id"]: j["peso"] for j in jobs}
    linhas = {}
    falhas = []
    feito = sum(j["peso"] for j in jobs if j.get("vazia"))
    fila = []
    for j in jobs:
        if j.get("vazia"):
            continue
        # carga completa retomada: parte que já ficou pronta antes da interrupção não baixa de novo
        if modo == "completo" and os.path.exists(j["arquivo"]):
            linhas[j["id"]] = pq.read_metadata(j["arquivo"]).num_rows
            feito += j["peso"]
            log(f"PARTE OK {j['id']}: {linhas[j['id']]:,} linhas (já estava pronta) | PROGRESSO {feito}/{peso_total}")
            continue
        fila.append(j)
    if len(fila) < len([j for j in jobs if not j.get("vazia")]):
        log(f"Retomando carga completa: {len(jobs) - len(fila)} partes já estavam prontas | PROGRESSO {feito}/{peso_total}")
    fila.sort(key=lambda j: -j["peso"])  # maiores primeiro: o fim fica equilibrado
    recarga = set()  # tabelas que pegaram uma recarga do app no meio
    with mp.Pool(PROCESSOS) as pool:
        for r in pool.imap_unordered(executar, fila):
            feito += pesos[r["id"]]
            if r["ok"]:
                linhas[r["id"]] = r["linhas"]
                log(f"PARTE OK {r['id']}: {r['linhas']:,} linhas | PROGRESSO {feito}/{peso_total}")
            else:
                falhas.append(r["id"])
                if "o cubo mudou" in r["erro"]:
                    recarga.add(r["id"].split("/")[0])
                log(f"PARTE ERRO {r['id']}: {r['erro']} | PROGRESSO {feito}/{peso_total}")
        # o Qlik recarregou o app no meio: refaz a tabela inteira (até 2 vezes), já com os dados novos
        for rodada in range(2):
            if not recarga:
                break
            log(f"Refazendo {len(recarga)} tabela(s) que pegaram recarga do app: {', '.join(sorted(recarga))}")
            filtro2 = {f"{cat[b]['app']}.{cat[b]['qlik']}" for b in recarga}
            jobs2, _ = planejar(modo, filtro2)
            falhas = [f for f in falhas if f.split("/")[0] not in recarga]
            for b in recarga:
                for k in [k for k in linhas if k.split("/")[0] == b]:
                    del linhas[k]
            recarga = set()
            for r in pool.imap_unordered(executar, [j for j in jobs2 if not j.get("vazia")]):
                if r["ok"]:
                    linhas[r["id"]] = r["linhas"]
                    log(f"PARTE OK {r['id']}: {r['linhas']:,} linhas (refeita)")
                else:
                    falhas.append(r["id"])
                    if "o cubo mudou" in r["erro"]:
                        recarga.add(r["id"].split("/")[0])
                    log(f"PARTE ERRO {r['id']}: {r['erro']}")
    # não publica tabela com parte que falhou (mantém a versão anterior)
    tab_falha = {f.split("/")[0] for f in falhas}
    cat_ok = {b: i for b, i in cat.items() if b not in tab_falha}
    montar(cat_ok)
    publicar(cat_ok, linhas, modo)
    # catálogo
    arq_cat = os.path.join(DESTINO, "_catalogo.json")
    antigo = json.load(open(arq_cat, encoding="utf-8")) if os.path.exists(arq_cat) else {}
    agora = dt.datetime.now().isoformat(timespec="seconds")
    for b, i in cat_ok.items():
        i["atualizado"] = agora
        i["linhas_ultima_carga"] = sum(v for k, v in linhas.items() if k == b or k.startswith(b + "/"))
        if i.get("particao"):  # total guardado = histórico travado + meses atualizados
            # linhas por mês ficam no catálogo: na nuvem só os meses desta carga estão na pasta local
            por_mes = dict(antigo.get(b, {}).get("linhas_por_mes", {}))
            pasta = os.path.join(DESTINO, b)
            if os.path.isdir(pasta):
                for f in os.listdir(pasta):
                    if f.endswith(".parquet"):
                        por_mes[f[:-8]] = pq.read_metadata(os.path.join(pasta, f)).num_rows
            i["linhas_por_mes"] = dict(sorted(por_mes.items()))
            i["meses_guardados"] = sorted(por_mes)
            i["linhas_total"] = sum(por_mes.values())
        else:
            i["linhas_total"] = i["linhas_ultima_carga"]
        antigo[b] = i
    json.dump(antigo, open(arq_cat, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    execucao = {}
    for j in jobs:
        b = j["tabela"]
        if b not in cat_ok:
            continue
        e = execucao.setdefault(b, {"app": cat_ok[b]["app"], "qlik": cat_ok[b]["qlik"], "particao": cat_ok[b].get("particao"),
                                    "meses": []})
        if j.get("mes") and j["mes"] not in e["meses"]:
            e["meses"].append(j["mes"])
    json.dump({"modo": modo, "tabelas": execucao}, open(os.path.join(PASTA, "ultima_execucao.json"), "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    if not falhas:
        shutil.rmtree(TRAB, ignore_errors=True)
        if modo == "completo" and os.path.exists(pendente):
            os.remove(pendente)
    log(f"=== Fim ({modo}) em {(time.time() - t0) / 60:.0f} min. Falhas: {', '.join(falhas) if falhas else 'nenhuma'}")
    sys.exit(1 if falhas else 0)


if __name__ == "__main__":
    mp.freeze_support()
    main()
