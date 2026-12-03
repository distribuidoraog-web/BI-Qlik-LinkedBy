"""
Vigia do Qlik LinkedBy (roda no GitHub Actions a cada 30 min).

1. Pergunta à API do Qlik quando cada app terminou a última recarga.
2. A cada 30 min: se o app Vendas recarregou, extrai só as VENDAS (Processos do mês + Cliente,
   Produto e EqVendas). Às 7h (carga do DIA): todas as tabelas dos dois apps, modo diário
   (histórico de meses fechados continua travado).
3. Confere o que foi extraído contra o Qlik (validar_partes.py). Com qualquer divergência NADA é enviado.
4. Envia os .parquet e o _catalogo.json para o SharePoint e grava o estado (_estado_nuvem.json).

    python vigia.py                 -> uso normal
    python vigia.py --forcar        -> extrai as vendas mesmo sem recarga nova
    python vigia.py --dia           -> carga do dia (tudo) agora
    python vigia.py --teste-local X -> usa a pasta X no lugar do SharePoint (teste no PC)
"""
import datetime as dt, json, os, shutil, subprocess, sys
import requests

PASTA = os.path.dirname(os.path.abspath(__file__))
SAIDA = os.path.join(PASTA, "saida")
TENANT = "linkedby.br.qlikcloud.com"
APPS = {"Vendas": "837af99f-8c70-4dc5-a577-f2b67692af12", "Financeiro": "64f28706-a651-4638-a149-f8626f58c37f"}
ESTADO = "_estado_nuvem.json"
OCUPADO = {"QUEUED", "RELOADING", "CANCELING"}
BRT = dt.timezone(dt.timedelta(hours=-3))
HORA_DIA = 7  # carga do dia (todas as tabelas)
# a cada 30 min, só o necessário para o painel de vendas (vendas do mês + cadastros que ele usa)
RAPIDAS = ["Vendas.Processos", "Vendas.Cliente", "Vendas.Produto", "Vendas.EqVendas"]


def log(m):
    print(f"{dt.datetime.now(BRT):%d/%m/%Y %H:%M:%S} {m}", flush=True)


class PastaLocal:
    """Imita o SharePoint numa pasta do PC (só para teste)."""
    def __init__(self, raiz):
        self.raiz = raiz

    def baixar(self, rel, local):
        src = os.path.join(self.raiz, rel)
        if not os.path.exists(src):
            return False
        os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
        shutil.copy(src, local)
        return True

    def enviar(self, local, rel):
        dst = os.path.join(self.raiz, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy(local, dst)


def chave():
    k = os.environ.get("QLIK_API_KEY")
    if not k:
        from qlik_engine import ler_chave
        k = ler_chave()
    return "".join(k.split())


def recargas(app_id):
    r = requests.get(f"https://{TENANT}/api/v1/reloads", params={"appId": app_id, "limit": 10},
                     headers={"Authorization": "Bearer " + chave()}, timeout=60)
    r.raise_for_status()
    return r.json().get("data", [])


def situacao():
    """{app: (fim da última recarga com sucesso, há recarga na fila/rodando?)}"""
    out = {}
    for nome, app_id in APPS.items():
        rs = recargas(app_id)
        ok = [x["endTime"] for x in rs if x.get("status") == "SUCCEEDED" and x.get("endTime")]
        # recarga na fila/rodando há menos de 3 h (registro mais velho que isso é considerado travado)
        corte = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S")
        ocupado = any(x.get("status") in OCUPADO and (x.get("creationTime") or "") >= corte for x in rs)
        out[nome] = (max(ok) if ok else None, ocupado)
    return out


def main():
    args = sys.argv[1:]
    forcar = "--forcar" in args
    if "--teste-local" in args:
        sp = PastaLocal(args[args.index("--teste-local") + 1])
    else:
        from sharepoint import SharePoint
        sp = SharePoint()
    shutil.rmtree(SAIDA, ignore_errors=True)
    os.makedirs(SAIDA)
    estado = {}
    if sp.baixar(ESTADO, os.path.join(PASTA, ESTADO)):
        estado = json.load(open(os.path.join(PASTA, ESTADO), encoding="utf-8"))
    sit = situacao()
    for nome, (fim, ocupado) in sit.items():
        log(f"{nome}: última recarga terminou {fim} | recarga na fila/rodando: {ocupado}")
    agora = dt.datetime.now(BRT)
    hoje = agora.strftime("%Y-%m-%d")
    # carga do DIA (tudo): às 7h, ou na primeira conferência depois das 7h se o GitHub pulou a das 7h
    dia = "--dia" in args or (agora.hour >= HORA_DIA and estado.get("dia") != hoje)
    if dia:
        if any(o for _, o in sit.values()):
            log("Carga do dia: há recarga do Qlik na fila/rodando; a próxima conferência faz a carga do dia.")
            return 0
        apps, filtro, marca = list(APPS), [], "dia"
        log("Carga do DIA: todas as tabelas dos dois apps (mês atual das tabelas grandes).")
    else:
        fim, ocupado = sit["Vendas"]
        ja = estado.get("vendas_rapido", "")
        log(f"Vendas (rápido): recarga {fim} | já extraída: {ja or '-'}")
        if ocupado:
            log("Recarga do Vendas na fila/rodando; espera ela acabar.")
            return 0
        if not (forcar or (fim and fim > ja)):
            log("Nada novo nas vendas. Fim.")
            return 0
        apps, filtro, marca = ["Vendas"], RAPIDAS, "rapido"
        log(f"Extraindo vendas: {', '.join(RAPIDAS)}")
    if not sp.baixar("_catalogo.json", os.path.join(SAIDA, "_catalogo.json")):
        log("ERRO: _catalogo.json não encontrado no destino (a carga completa inicial é feita no PC).")
        return 1
    # registro da execução anterior nunca pode ser validado no lugar desta
    for velho in ("ultima_execucao.json", "validacao.txt"):
        if os.path.exists(os.path.join(PASTA, velho)):
            os.remove(os.path.join(PASTA, velho))
    amb = dict(os.environ, QLIK_DESTINO=SAIDA, QLIK_APPS=",".join(apps), PYTHONIOENCODING="utf-8")
    r1 = subprocess.run([sys.executable, "-u", os.path.join(PASTA, "extrair_qlik.py"), "--diario"] + filtro, env=amb)
    if r1.returncode != 0:
        log("A extração teve falha em alguma parte. Nada é enviado; a próxima conferência tenta de novo.")
        return 1
    # o Qlik recarregou durante a extração? então os dados podem estar misturados e a validação
    # compararia com dados novos: não valida, não envia, e NÃO é falha (a próxima conferência refaz)
    def recarregou():
        depois = situacao()
        for nome in apps:
            if depois[nome][0] != sit[nome][0] or depois[nome][1]:
                log(f"{nome} recarregou durante a extração. Nada é enviado; a próxima conferência refaz.")
                return True
        return False
    if recarregou():
        return 0
    r2 = subprocess.run([sys.executable, "-u", os.path.join(PASTA, "validar_partes.py")], env=amb)
    if recarregou():
        return 0
    if r2.returncode != 0:
        log("Validação contra o Qlik com divergência. Nada é enviado; a próxima conferência tenta de novo.")
        return 1
    enviados = 0
    for raiz, _, arqs in os.walk(SAIDA):
        for a in sorted(arqs):
            if a.endswith(".parquet"):
                local = os.path.join(raiz, a)
                sp.enviar(local, os.path.relpath(local, SAIDA).replace(os.sep, "/"))
                enviados += 1
    sp.enviar(os.path.join(SAIDA, "_catalogo.json"), "_catalogo.json")  # por último: marca a carga como completa
    estado["vendas_rapido"] = sit["Vendas"][0]  # as duas cargas levam as vendas
    if marca == "dia":
        estado["dia"] = hoje
        estado["Financeiro"] = sit["Financeiro"][0]
    estado["ultima_extracao"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    json.dump(estado, open(os.path.join(PASTA, ESTADO), "w", encoding="utf-8"), indent=1)
    sp.enviar(os.path.join(PASTA, ESTADO), ESTADO)
    log(f"Pronto: {enviados} arquivos enviados ({', '.join(apps)}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
