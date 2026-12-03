"""Cliente mínimo da Engine API do Qlik Cloud (websocket JSON-RPC)."""
import json, os, uuid, websocket

TENANT = "linkedby.br.qlikcloud.com"
PASTA = os.path.dirname(os.path.abspath(__file__))


def ler_chave():
    # na nuvem (GitHub Actions) a chave vem do cofre de segredos, nunca de arquivo
    if os.environ.get("QLIK_API_KEY"):
        return "".join(os.environ["QLIK_API_KEY"].split())
    with open(os.path.join(PASTA, "api_credencial.txt"), encoding="utf-8") as f:
        return "".join(f.read().split())


class QlikApp:
    def __init__(self, app_id, chave=None):
        chave = chave or ler_chave()
        # identity própria: cada conexão tem sua sessão (seleções de uma não afetam a outra)
        ident = uuid.uuid4().hex
        self.ws = websocket.create_connection(
            f"wss://{TENANT}/app/{app_id}/identity/{ident}",
            header=[f"Authorization: Bearer {chave}"],
            timeout=600,
        )
        self._id = 0
        r = self.call(-1, "OpenDoc", [app_id])
        self.doc = r["qReturn"]["qHandle"]

    def call(self, handle, method, params=None):
        self._id += 1
        my = self._id
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": my, "handle": handle,
                                 "method": method, "params": params or []}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") != my:
                continue  # notificações (OnConnected etc.)
            if "error" in m:
                raise RuntimeError(f"{method}: {m['error']}")
            return m["result"]

    def close(self):
        self.ws.close()
