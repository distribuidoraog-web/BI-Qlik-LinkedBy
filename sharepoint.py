"""
Leitura e gravação de arquivos na pasta "Qlik LinkedBy" do SharePoint (site BASE DE DADOS BI),
pelo Microsoft Graph, com o aplicativo registrado no Entra ID da OG (sem login de pessoa).

Variáveis de ambiente (segredos do GitHub):
    SP_TENANT_ID, SP_CLIENT_ID, SP_CLIENT_SECRET
"""
import os, time
import requests

HOST = "distribuidoraog907.sharepoint.com"
SITE = "/sites/BASEDEDADOSBI"
PASTA = "00 - Base de Dados - OG/Qlik LinkedBy"
G = "https://graph.microsoft.com/v1.0"
PEDACO = 320 * 1024 * 30  # ~9,4 MB (múltiplo de 320 KiB, exigência do Graph)


class SharePoint:
    def __init__(self):
        self._token, self._exp = None, 0
        self.s = requests.Session()
        site = self.get(f"{G}/sites/{HOST}:{SITE}").json()
        drives = self.get(f"{G}/sites/{site['id']}/drives").json()["value"]
        # a biblioteca padrão do site ("Documentos"), que é a sincronizada no OneDrive como "BASE DE DADOS BI - Documentos"
        padrao = self.get(f"{G}/sites/{site['id']}/drive").json()
        self.drive = next((d["id"] for d in drives if d["id"] == padrao["id"]), padrao["id"])

    def token(self):
        if time.time() > self._exp - 300:
            r = requests.post(f"https://login.microsoftonline.com/{os.environ['SP_TENANT_ID']}/oauth2/v2.0/token", data={
                "client_id": os.environ["SP_CLIENT_ID"], "client_secret": os.environ["SP_CLIENT_SECRET"],
                "scope": "https://graph.microsoft.com/.default", "grant_type": "client_credentials"}, timeout=60)
            r.raise_for_status()
            j = r.json()
            self._token, self._exp = j["access_token"], time.time() + int(j["expires_in"])
        return self._token

    def _req(self, metodo, url, **kw):
        for tentativa in range(6):
            h = kw.pop("headers", {}) or {}
            if url.startswith(G):
                h["Authorization"] = "Bearer " + self.token()
            r = self.s.request(metodo, url, headers=h, timeout=300, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(int(r.headers.get("Retry-After", 5 * (tentativa + 1))))
                continue
            return r
        return r

    def get(self, url):
        r = self._req("GET", url)
        r.raise_for_status()
        return r

    def _item(self, rel):
        return f"{G}/drives/{self.drive}/root:/{PASTA}/{rel}"

    def baixar(self, rel, local):
        """Baixa o arquivo; devolve False se não existir."""
        r = self._req("GET", self._item(rel) + ":/content")
        if r.status_code == 404:
            return False
        r.raise_for_status()
        os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
        open(local, "wb").write(r.content)
        return True

    def enviar(self, local, rel):
        """Envia (substitui) o arquivo. Usa sessão de upload: serve para qualquer tamanho."""
        tam = os.path.getsize(local)
        r = self._req("POST", self._item(rel) + ":/createUploadSession",
                      json={"item": {"@microsoft.graph.conflictBehavior": "replace"}})
        r.raise_for_status()
        url = r.json()["uploadUrl"]
        with open(local, "rb") as f:
            ini = 0
            while True:
                dados = f.read(PEDACO)
                fim = ini + len(dados) - 1
                h = {"Content-Length": str(len(dados))}
                if tam:
                    h["Content-Range"] = f"bytes {ini}-{fim}/{tam}"
                else:
                    h["Content-Range"] = "bytes 0-0/0"
                r = self._req("PUT", url, data=dados, headers=h)
                if r.status_code not in (200, 201, 202):
                    raise RuntimeError(f"upload {rel}: {r.status_code} {r.text[:300]}")
                ini = fim + 1
                if ini >= tam:
                    break
        if r.status_code not in (200, 201):
            raise RuntimeError(f"upload {rel} não concluiu: {r.status_code}")
