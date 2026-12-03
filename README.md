# A Ponte: um agente A2A com MCP por dentro

Entrega do desafio "A Ponte". São dois processos Python que conversam por HTTP:

- **`servidor-mcp/`**: o servidor MCP da central de salas. Usa Streamable HTTP em `:7301/mcp` (revisão `2026-07-28`, SDK `mcp==2.3.0`) e oferece as tools `listar_salas`, `consultar_disponibilidade` e `reservar_sala` (esta com MRTR), além do resource `politica://uso`.
- **`agente/`**: o agente de reservas. Por dentro, é host MCP (cliente do servidor acima). Por fora, é servidor A2A v1.0 (`a2a-sdk==1.4.0`), com o card em `:7300/.well-known/agent-card.json` e JSON-RPC em `:7300/a2a`. Não há LLM: o pedido e a resposta à pausa seguem formatos fixos.

`dados/`, `validador/` e `exemplos/` estão como vieram do starter.

## Como rodar

Pré-requisitos: Docker com Compose v2 e Python 3.10+ (este só para o validador, que usa apenas a biblioteca padrão). Os dois processos rodam em containers, construídos a partir de `uv.lock`, e as portas 7300 e 7301 são publicadas no host.

**1. Clonar e criar o segredo do `requestState`.** O servidor MCP não sobe sem `REQUEST_STATE_SECRET` (mínimo de 32 bytes). Gere o seu próprio segredo e nunca o publique:

```bash
git clone https://github.com/javielrezende/mba-ia-desafio-a2a-com-mcp.git
cd mba-ia-desafio-a2a-com-mcp
echo "REQUEST_STATE_SECRET=$(python3 -c 'import secrets; print(secrets.token_hex(32))')" > .env
```

O `.env` está no `.gitignore` e o `docker compose` o lê sozinho. As demais variáveis são opcionais e estão documentadas em `.env.example`. Outra opção é exportar a variável no shell em que o compose vai rodar:

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

Os dois processos do servidor MCP (antes e depois de um restart) precisam usar o mesmo valor para que um `requestState` emitido antes continue válido.

**2. Subir os dois processos, cada um no seu terminal.** O stderr do servidor MCP fica visível no terminal 1.

```bash
# terminal 1: servidor MCP (porta 7301), com o log de requests no stderr
docker compose up --build servidor-mcp

# terminal 2: agente A2A (porta 7300)
docker compose up --build --no-deps agente
```

Conferência rápida: `curl http://localhost:7300/.well-known/agent-card.json`.

**3. Rodar o validador** com os dois processos recém-iniciados. As reservas ficam em memória, então reinicie os processos (`docker compose restart servidor-mcp agente`) antes de cada nova execução:

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Sem Python no host, o validador também roda num container: `docker compose run --rm validador`.

**Reiniciar o servidor MCP** (passo 12 do fluxo do avaliador, retry depois de restart): `docker compose restart servidor-mcp`. As reservas se perdem, mas o `requestState` continua válido.

**Encerrar:** `docker compose down`.

## Onde a ponte acontece

A ponte está em `agente/executor.py`, que faz a costura, e em `agente/mcp_host.py`, que é o cliente MCP. O `McpHost.call_tool` (`agente/mcp_host.py:209-239`) chama `reservar_sala` com `allow_input_required=True` e sem callback de elicitation. Por isso o `input_required` chega cru e vira um `ToolInputRequired`, que guarda a chave do `inputRequests`, as opções do `enum` e o `requestState` opaco (`agente/mcp_host.py:265-281`). Em `BookingExecutor._settle` (`agente/executor.py:168-173`), esse resultado vira `TASK_STATE_INPUT_REQUIRED`: o executor guarda um `PausedTask` em `self._paused[task_id]` e devolve exatamente `alternativas: a, b` na ordem do `enum`. O caminho de volta está em `BookingExecutor._resume` (`agente/executor.py:136-154`). A escolha só é aceita se estiver no `enum` (caso contrário, a Task continua pausada e a lista se repete). Em seguida, o `PausedTask` sai do dicionário e `McpHost.answer_choice` (`agente/mcp_host.py:241-262`) refaz o `tools/call` original com `inputResponses` sob a mesma chave (`accept` com a sala, ou `decline` para `escolha=recusar`) e com o `requestState` intacto. O SDK atribui um id JSON-RPC novo a cada envio, então o retry nunca repete o id do request inicial. No servidor, quem decide perguntar é o resolver `escolha_de_sala` (`servidor-mcp/server.py:117-136`), e quem lê o retry é `reservar_sala` (`servidor-mcp/server.py:158-186`).

## Decisões técnicas

**Proteção do `requestState`.** O servidor usa o utilitário do próprio SDK, `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=...)` (`servidor-mcp/server.py:46-49`). O token é cifrado e autenticado com AES-256-GCM, a partir de uma chave derivada por HKDF do segredo, e fica vinculado ao método, ao nome da tool e a um digest dos argumentos. Um token com um caractere trocado, expirado ou apresentado com argumentos diferentes dos selados é rejeitado com `-32602` (é o caminho "rejeita o estado" que o enunciado aceita). O servidor não guarda nada entre o `input_required` e o retry: o resolver recalcula as alternativas a partir dos argumentos, e o estado viaja no token. Por isso o retry funciona depois de um restart. O segredo vem só do ambiente: `servidor-mcp/env.py:37-42` aborta a inicialização se ele faltar ou tiver menos de 32 bytes.

**Validade do `requestState`.** São **600 s (10 minutos)** por padrão. O valor pode ser ajustado em `REQUEST_STATE_TTL_SECONDS`, e `servidor-mcp/env.py:44-46` recusa qualquer coisa fora de 300–1800 s (os 5 a 30 minutos do enunciado).

**Estado das Tasks.** As Tasks ficam no `InMemoryTaskStore` do a2a-sdk (`agente/web.py:87-91`), que guarda id, contextId, estado, histórico e artifacts e responde ao `GetTask`. O estado pausado de cada Task fica num dicionário em memória do executor, `task_id → PausedTask` (`agente/executor.py:71`), com a tool, os argumentos, a chave do `inputRequests`, as opções, o `requestState`, a versão da política e o trace-id. Como a chave é a Task, duas Tasks pausadas ao mesmo tempo nunca trocam de `requestState`. O `requestState` nunca é escrito em nenhuma mensagem, artifact ou card A2A, e o agente não o abre nem o interpreta.

**Outras decisões e limitações dos SDKs** (com evidência, como o enunciado pede):

- **Capability de elicitation do agente.** O `ClientSession` do `mcp` 2.3.0 só declara elicitation quando há callback, e nesse caso declara `form` e `url`. Sem callback, não declara nada:

  ```python
  # mcp/client/session.py (mcp 2.3.0), ClientSession._build_capabilities
  elicitation = (
      types.ElicitationCapability(form=types.FormElicitationCapability(), url=types.UrlElicitationCapability())
      if self._elicitation_callback is not _default_elicitation_callback
      else None
  )
  ```

  Também não dá para passar a capability pelo `_meta` de cada chamada, porque o carimbo da sessão escreve `io.modelcontextprotocol/clientCapabilities` por último (`meta[CLIENT_CAPABILITIES_META_KEY] = capabilities`). O agente precisa ver o `input_required` cru (sem callback) e declarar exatamente `{"elicitation": {"form": {}}}`. A saída foi a subclasse `FormOnlyElicitationSession` (`agente/mcp_host.py:42-57`), que sobrescreve só a capability. O método sobrescrito é privado, e por isso a versão do SDK está travada.
- **`A2A-Version` ausente.** O a2a-sdk 1.4.0 segue a regra da spec "sem header, é 0.3" e responde `-32009` a todo request sem `A2A-Version` (`a2a/utils/version_validator.py`: *"If the header is missing or empty, it is interpreted as `constants.PROTOCOL_VERSION_0_3`"*). O validador e o `exemplos/wire/08` usam métodos v1.0 (`SendMessage`, `GetTask`) sem esse header. Por isso, `A2AVersionDefaultContextBuilder` (`agente/web.py:68-81`) assume `1.0` **apenas quando o header falta**. Um `A2A-Version: 0.3` explícito continua sendo recusado.
- **Forma do `history` da Task.** O a2a-sdk deixa a mensagem do status corrente em `status.message` e só a acrescenta ao `history` quando chega o status seguinte. Os wires 08–10 foram capturados com outro SDK, que já repete a mensagem no `history`. Também há outras diferenças em relação aos wires: ids em UUID e `artifacts: []` omitido quando vazio. Seguindo o enunciado ("onde os SDKs divergem, os critérios aceitam as duas formas"), o comportamento do SDK foi mantido.
- **Hosts permitidos no servidor MCP.** A proteção contra DNS rebinding do SDK só libera loopback quando o servidor escuta em `127.0.0.1`. No compose, o agente chama `servidor-mcp:7301`, e esse `Host` recebia `421`. A proteção foi mantida, e a lista de hosts aceitos vem de `MCP_ALLOWED_HOSTS` (`servidor-mcp/server.py:202-211`, valor em `compose.yaml`).
- **Log no stderr.** Um middleware ASGI na frente do transporte (`servidor-mcp/logging_middleware.py`) registra uma linha por request, com método, id, alvo (tool/URI), `retry=true` quando há `requestState` e o `traceparent` do `_meta`. Requests que o SDK rejeita (`_meta` incompleto, header divergente) também são registrados. O agente propaga o trace-id do header `traceparent` A2A em todo request MCP da Task, com span-id novo a cada request. Sem header, o agente gera um trace-id por Task.
- **Descoberta e política em runtime.** Antes de cada `tools/call`, o agente faz `tools/list` e confere que `reservar_sala` está disponível e que os campos obrigatórios do `inputSchema` são os que o pedido traz. Ele também lê `politica://uso` e extrai a versão da primeira linha, que vai para o campo `politica` do artifact `reserva`. O agente não contém nenhuma regra de sala.
- **Mensagens próprias, fora das listadas no enunciado:** um pedido A2A fora do formato fixo termina em `FAILED` com `Pedido invalido: use reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>`. A recusa termina em `CANCELED` com `Reserva nao realizada: recusado.`. Uma data que não é ISO 8601 devolve `isError` com `Intervalo invalido: inicio e fim devem ser datas ISO 8601`.
- **Chave do `inputRequests`.** É gerada pelo SDK a partir do resolver (`__main__:escolha_de_sala`, igual à dos wires), porque o servidor roda como `python server.py`.
- **Docker.** Container e compose estão fora do escopo do enunciado. Aqui são só um arquivo de apoio para rodar tudo sem instalar dependências no host. As versões estão travadas com `==` em cada `pyproject.toml` e em `uv.lock`.

## Saída do validador

Última execução, com os dois processos recém-iniciados (`docker compose up`) a partir de um clone limpo:

```text
trace-id desta execucao: 29951268853edcc3e267e12d13bf83d6
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
