# Robô do Qlik LinkedBy na nuvem: passo a passo

O robô roda no GitHub Actions e não depende do PC.

- **A cada 30 min, só as vendas.** Ele pergunta ao Qlik se o app Vendas terminou uma recarga nova.
  - Se não houve, encerra em menos de 1 minuto.
  - Se houve, baixa as vendas do mês (`Vendas Processos`) e os cadastros que o painel usa (`Cliente`, `Produto`, `EqVendas`). Cada dia do mês é baixado em paralelo.
- **Às 7h, todo o resto.** A primeira rodada depois das 7h faz a carga do dia: todas as tabelas do Vendas e do Financeiro. Se o GitHub pular a rodada das 7h, a seguinte faz a carga.
- Em todas as rodadas:
  - O histórico dos meses fechados continua travado.
  - Tudo é conferido contra o Qlik antes de enviar. Com qualquer diferença, nada é enviado e a próxima rodada tenta de novo.
  - Se o Qlik estiver recarregando, ele espera a recarga acabar.
  - Os arquivos vão para a mesma pasta do SharePoint que o Power BI já lê (`00 - Base de Dados - OG\Qlik LinkedBy`).

---

## 1. Registrar o robô no Microsoft 365 (feito pelo administrador)

1. Abra **https://entra.microsoft.com** e entre com a conta de administrador.
2. Vá em **Aplicativos → Registros de aplicativo → Novo registro**.
   - Nome: `Robo Qlik LinkedBy`
   - Tipos de conta: *Somente contas deste diretório organizacional*
   - Clique em **Registrar**.
3. Na tela do aplicativo, anote dois códigos (eles não são segredo):
   - **ID do aplicativo (cliente)**
   - **ID do diretório (locatário)**
4. Configure as permissões:
   1. Abra **Permissões de APIs → Adicionar uma permissão → Microsoft Graph → Permissões de aplicativo**.
   2. Marque **Sites.Selected**. Essa permissão dá acesso só aos sites liberados no passo 2, nada mais.
   3. Clique em **Adicionar permissões** e depois em **Conceder consentimento do administrador para DISTRIBUIDORA OG**.
5. Crie o segredo do robô:
   1. Abra **Certificados e segredos → Novo segredo do cliente**, com validade de 24 meses, e clique em **Adicionar**.
   2. O **Valor** aparece uma vez só. Cole-o direto no GitHub (passo 3) e não mande para ninguém.

## 2. Liberar o robô só no site BASE DE DADOS BI

Feito no Graph Explorer, com a conta de administrador. O Claude pode guiar pelo navegador.

1. Abra **https://developer.microsoft.com/graph/graph-explorer** e entre.
2. Faça um GET em `https://graph.microsoft.com/v1.0/sites/distribuidoraog907.sharepoint.com:/sites/BASEDEDADOSBI` e anote o campo `id` da resposta.
3. Faça um POST em `https://graph.microsoft.com/v1.0/sites/{id}/permissions` com este corpo:
   ```json
   {"roles": ["write"],
    "grantedToIdentities": [{"application": {"id": "<ID do aplicativo (cliente)>", "displayName": "Robo Qlik LinkedBy"}}]}
   ```
   Se o Graph Explorer pedir consentimento para `Sites.FullControl.All`, aceite. Isso vale só para o Graph Explorer, com a sua conta.

## 3. Guardar os segredos no GitHub

No repositório, abra **Settings → Secrets and variables → Actions → New repository secret** e crie os quatro:

| Nome | Valor |
|---|---|
| `QLIK_API_KEY` | a chave do Qlik (a mesma do `api_credencial.txt`) |
| `SP_TENANT_ID` | ID do diretório (locatário) |
| `SP_CLIENT_ID` | ID do aplicativo (cliente) |
| `SP_CLIENT_SECRET` | o Valor do segredo do passo 1 |

## 4. Primeira rodada

1. Abra **Actions → Vigia Qlik LinkedBy → Run workflow**, marque **forcar** e clique em **Run**.
2. Quando ficar verde, a nuvem passou a cuidar das extrações. A partir daí, desligue a tarefa do Windows que roda `atualizar_qlik.bat` às 05:00, para os dois não gravarem ao mesmo tempo.

## 5. Power BI Service (licença Pro: até 8 atualizações por dia)

Horários definidos pelo Álvaro (03/12/2026) para a atualização agendada do conjunto de dados no Service:

**11:00, 14:00, 16:00, 17:00 e 22:00**

O Vendas recarrega no Qlik por volta de 06:00, 08–10:00, 12:00, 14:00, 16:00, 18:00, 20:00 e 22–23:30. O robô deixa os arquivos prontos de 20 a 40 minutos depois de cada recarga. Por isso, cada atualização do Power BI mostra as vendas da recarga anterior:

| Atualização | Mostra a recarga de |
|---|---|
| 11:00 | ~10:00 |
| 14:00 | ~12:00 |
| 16:00 | ~14:00 |
| 17:00 | ~16:00 |
| 22:00 | ~20:00 |

## Se der erro

- O GitHub manda e-mail quando uma rodada falha.
- Clique na rodada vermelha em **Actions** para ver o motivo. O log mostra só nomes de tabelas e quantidade de linhas, nunca valores.
- O segredo do Entra vence em 24 meses. Antes disso, crie um novo no passo 1.5 e troque o `SP_CLIENT_SECRET`.
