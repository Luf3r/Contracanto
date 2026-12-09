# Receita: jogo Roblox com Rojo, Open Cloud e Studio

Este guia junta as opções do Contracanto para orquestrar um jogo no Roblox Studio. O código Luau fica no repositório e é sincronizado pelo [Rojo](https://rojo.space/docs/). Os testes rodam na nuvem, pela Luau Execution do Open Cloud. Modelos 3D e o playtest ficam com o arquiteto e o operador.

## Layout do repositório

```text
default.project.json      # projeto do Rojo
src/
  server/                 # ServerScriptService
  client/                 # StarterPlayerScripts
  shared/                 # ReplicatedStorage
    AssetIds.lua          # manifesto de IDs dos assets enviados ao Roblox
tests/
  cloud.luau              # suíte que roda na Luau Execution
build/                    # saída local do rojo build, ignorada pelo Git
```

Acrescente ao `.gitignore`:

```text
.agent-runs/
build/
*.rbxl
*.rbxlx
```

O comando de testes do exemplo grava o `.rbxl` numa pasta temporária, fora do repositório. O `build/` serve só a builds feitos à mão.

## Configuração do servidor MCP

Exemplo de `.mcp.json`. Não ponha a chave do Open Cloud no arquivo: defina `ROBLOX_API_KEY` no ambiente do usuário antes de abrir o app, e o servidor a herda.

```json
{
  "mcpServers": {
    "antigravity-orchestrator": {
      "command": "contracanto-mcp",
      "env": {
        "CONTRACANTO_REPO": "<caminho do jogo>",
        "CONTRACANTO_TEST_COMMAND": "[\"python\", \"examples/roblox/cloud_tests.py\"]",
        "CONTRACANTO_SETUP_COMMAND": "[]",
        "CONTRACANTO_SECRET_ENV": "[\"ROBLOX_API_KEY\"]",
        "CONTRACANTO_TEST_CONCURRENCY": "2",
        "CONTRACANTO_BLOCK_BINARIES": "1",
        "CONTRACANTO_REQUIRED_ENV": "[\"ROBLOX_API_KEY\", \"ROBLOX_UNIVERSE_ID\", \"ROBLOX_PLACE_ID\"]",
        "CONTRACANTO_REQUIRED_TOOLS": "[\"rojo\"]",
        "ROBLOX_UNIVERSE_ID": "<universe de teste>",
        "ROBLOX_PLACE_ID": "<place de teste>"
      }
    }
  }
}
```

Copie `examples/roblox/cloud_tests.py` para o repositório do jogo, por exemplo em `scripts/cloud_tests.py`, e ajuste o comando de testes.

- `CONTRACANTO_SECRET_ENV` tira a chave do ambiente do executor e do revisor. O comando de testes continua a recebê-la. O filtro não substitui o sandbox: não grave a chave em arquivo dentro do repositório.
- `CONTRACANTO_TEST_CONCURRENCY=2` põe os comandos de testes numa fila. A criação de tarefas da Luau Execution aceita 5 pedidos por minuto por dono da chave, e cada place aceita no máximo 10 tarefas não concluídas. Com mais de 2 testes ao mesmo tempo, o limite por minuto estoura com facilidade. O script repete a criação com espera crescente quando recebe HTTP 429.
- `CONTRACANTO_BLOCK_BINARIES=1` faz uma tarefa que commita um FBX, uma textura ou um `.rbxm` falhar com a categoria `scope`. Libere o que for intencional com `CONTRACANTO_BINARY_ALLOW`, por exemplo `["assets/icons/*.png"]`.
- `CONTRACANTO_REQUIRED_ENV` e `CONTRACANTO_REQUIRED_TOOLS` recusam a submissão antes de reservar a execução quando falta a chave, um ID ou o `rojo`, em vez de deixar o executor gastar tokens até os testes falharem.

## Modelos e assets

Modelos são gerados e enviados ao Roblox pelo arquiteto, ou pelo operador, **antes** de submeter o plano. O Contracanto nunca gera nem envia assets, e os executores não têm servidores MCP.

1. Gere o modelo e envie-o (Studio, Asset Manager ou a Assets API).
2. Anote o ID em `src/shared/AssetIds.lua` num commit do operador, ou deixe que a tarefa que usa o asset o acrescente.
3. A tarefa que usa o asset põe `src/shared/AssetIds.lua` em `files` e lê o ID de lá. Ela nunca inclui o binário.

## Testes na nuvem

`examples/roblox/cloud_tests.py` usa só a biblioteca padrão do Python:

1. roda `rojo build <projeto> --output <pasta temporária>/place.rbxl`;
2. envia o `.rbxl` à place de teste como versão salva, **não publicada**, e consulta a operação até receber o número da versão;
3. cria uma tarefa da Luau Execution com o conteúdo de `tests/cloud.luau`, nessa versão;
4. consulta a tarefa até `COMPLETE`, `FAILED` ou `CANCELLED` e imprime os logs (`print`);
5. sai com 0 só se a tarefa terminar em `COMPLETE` e o script devolver `{ ok = true, summary = "…" }`.

Exemplo mínimo de `tests/cloud.luau`:

```lua
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local falhas, total = 0, 0
for _, modulo in ReplicatedStorage.Tests:GetChildren() do
	total += 1
	local ok, erro = pcall(require(modulo))
	if not ok then
		falhas += 1
		print(modulo.Name .. ": " .. tostring(erro))
	end
end
return { ok = falhas == 0, summary = `{total} testes, {falhas} falhas` }
```

Variáveis do script: `ROBLOX_API_KEY`, `ROBLOX_UNIVERSE_ID` e `ROBLOX_PLACE_ID` (obrigatórias), `ROBLOX_TEST_SCRIPT` (padrão `tests/cloud.luau`), `ROJO_PROJECT` (padrão `default.project.json`) e `ROBLOX_TEST_TIMEOUT` (segundos, de 1 a 300, padrão 300). A chave nunca é impressa.

Use uma place só de testes, numa universe separada da que os jogadores usam. A chave precisa ser de um usuário, com acesso a essa universe e com os escopos `universe-places:write` (salvar versões) e `universe.place.luau-execution-session:write` (criar e ler tarefas). Ela não precisa de `universe:publish`: o script nunca publica.

### Endpoints

Conferidos na documentação oficial em 9 de dezembro de 2026. Todos usam o cabeçalho `x-api-key`.

| Passo | Endpoint | Documentação |
| --- | --- | --- |
| Salvar a versão | `PATCH https://apis.roblox.com/assets/v1/assets/{placeId}`, multipart com `request={"assetId": …, "assetType": "Place", "published": false}` e `fileContent` (`application/octet-stream` para `.rbxl`) | [Publicar places com chaves de API](https://create.roblox.com/docs/cloud/guides/usage-place-publishing), [Assets](https://create.roblox.com/docs/cloud/reference/features/assets) |
| Esperar o envio | `GET https://apis.roblox.com/assets/v1/operations/{operationId}` até `done`; a versão vem em `response.revisionId` | [Assets](https://create.roblox.com/docs/cloud/reference/features/assets) |
| Criar a tarefa | `POST https://apis.roblox.com/cloud/v2/universes/{universeId}/places/{placeId}/versions/{versionId}/luau-execution-session-tasks` com `{"script": …, "timeout": "300s"}` | [Luau Execution](https://create.roblox.com/docs/cloud/reference/features/luau-execution) |
| Consultar a tarefa | `GET https://apis.roblox.com/cloud/v2/{path}`, com o `path` devolvido na criação | [Luau Execution](https://create.roblox.com/docs/cloud/reference/features/luau-execution) |
| Ler os logs | `GET https://apis.roblox.com/cloud/v2/{path}/logs` | [Luau Execution](https://create.roblox.com/docs/cloud/reference/features/luau-execution) |

O guia de publicação de places mostra a mesma chamada com `"published": true`. O script usa `false`, que só salva a versão. A documentação não mostra o formato de `timeout`. O script manda uma duração em segundos no formato JSON do protobuf (`"300s"`); se a API recusar, remova o campo, e vale o padrão de 5 minutos.

### Limites da Luau Execution

- Cada tarefa roda até 5 minutos.
- Uma place aceita no máximo 10 tarefas não concluídas; acima disso, HTTP 429.
- A criação de tarefas aceita 5 pedidos por minuto por dono da chave, a consulta 200 e os logs 45.
- O script tem até 4 MB, e o retorno, depois de serializado em JSON, também.
- Os logs guardam até 450 KB, e a tarefa e os logs ficam disponíveis por 24 horas.
- Mudanças no modelo de dados não persistem, a física não roda e scripts de servidor ou locais não rodam sozinhos: a suíte precisa chamar com `require` o que testa.

## Playtest no Studio

O revisor não joga. Para conferir jogando, o arquiteto acompanha a execução com o Studio aberto e o `rojo serve` ligado na raiz do repositório, que recebe cada commit integrado. O Contracanto nunca publica a place para jogadores.
