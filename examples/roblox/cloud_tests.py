"""Roda a suíte de testes de um jogo Roblox na nuvem, pela Luau Execution do Open Cloud.

Uso, como comando de testes do Contracanto: python examples/roblox/cloud_tests.py

Passos:
1. `rojo build` gera o `.rbxl` numa pasta temporária, nunca no repositório;
2. o arquivo é enviado à place de teste como versão salva, não publicada (Assets API, PATCH com
   `published: false`), e a operação é consultada até devolver o número da versão;
3. uma tarefa da Luau Execution roda o script de testes nessa versão;
4. o estado da tarefa é consultado até terminar, e os logs (`print`) vão para a saída.

Sai com 0 só se a tarefa terminar em COMPLETE e o script devolver uma tabela com `ok = true`,
por exemplo `return { ok = falhas == 0, summary = "12 testes, 0 falhas" }`.

Variáveis de ambiente:
- ROBLOX_API_KEY: chave do Open Cloud com `universe-places:write` e
  `universe.place.luau-execution-session:write` na universe de teste. Nunca é impressa.
- ROBLOX_UNIVERSE_ID e ROBLOX_PLACE_ID: a place de teste, separada da que os jogadores usam.
- ROBLOX_TEST_SCRIPT (opcional): script Luau dos testes, padrão `tests/cloud.luau`.
- ROJO_PROJECT (opcional): projeto do Rojo, padrão `default.project.json`.
- ROBLOX_TEST_TIMEOUT (opcional): segundos da tarefa na nuvem, de 1 a 300, padrão 300.

Só usa a biblioteca padrão. Endpoints conferidos em dezembro de 2026; veja docs/roblox.md.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

API = 'https://apis.roblox.com'
POLL_INTERVAL = 3.0
# A criação de tarefas aceita 5 pedidos por minuto por dono da chave; um 429 espera e repete.
CREATE_RETRIES = 6
FINAL_STATES = ('COMPLETE', 'FAILED', 'CANCELLED')
REQUIRED = ('ROBLOX_API_KEY', 'ROBLOX_UNIVERSE_ID', 'ROBLOX_PLACE_ID')


class Failure(Exception):
    """Erro com mensagem pronta para o operador; o script sai com código 1."""


def settings(env: Mapping[str, str]) -> dict[str, str]:
    missing = [name for name in REQUIRED if not env.get(name, '').strip()]
    if missing:
        raise Failure('Variável de ambiente ausente ou vazia: ' + ', '.join(missing))
    for name in ('ROBLOX_UNIVERSE_ID', 'ROBLOX_PLACE_ID'):
        if not env[name].strip().isdigit():
            raise Failure(f'{name} deve ser um número')
    timeout = env.get('ROBLOX_TEST_TIMEOUT', '').strip() or '300'
    if not timeout.isdigit() or not 1 <= int(timeout) <= 300:
        raise Failure('ROBLOX_TEST_TIMEOUT deve ser um inteiro de 1 a 300')
    return {
        'key': env['ROBLOX_API_KEY'].strip(),
        'universe': env['ROBLOX_UNIVERSE_ID'].strip(),
        'place': env['ROBLOX_PLACE_ID'].strip(),
        'script': env.get('ROBLOX_TEST_SCRIPT', '').strip() or 'tests/cloud.luau',
        'project': env.get('ROJO_PROJECT', '').strip() or 'default.project.json',
        'timeout': timeout,
    }


def request(
    method: str, url: str, key: str, body: bytes | None = None, content_type: str = 'application/json'
) -> dict[str, Any]:
    """Pedido ao Open Cloud; devolve o JSON da resposta. Um erro HTTP vira HTTPError."""
    headers = {'x-api-key': key}
    if body is not None:
        headers['Content-Type'] = content_type
    with urllib.request.urlopen(urllib.request.Request(url, body, headers, method=method), timeout=60) as response:
        data = json.loads(response.read().decode('utf-8') or '{}')
    if not isinstance(data, dict):
        raise Failure(f'Resposta inesperada de {method} {url}')
    return data


def http_error(error: urllib.error.HTTPError, action: str) -> Failure:
    """Falha legível de um erro HTTP; o corpo do Open Cloud não traz a chave."""
    detail = error.read().decode('utf-8', errors='replace')[:500]
    return Failure(f'{action}: HTTP {error.code} {detail}')


def build(project: str, folder: Path) -> Path:
    rojo = shutil.which('rojo')
    if rojo is None:
        raise Failure('rojo não encontrado no PATH')
    output = folder / 'place.rbxl'
    result = subprocess.run([rojo, 'build', project, '--output', str(output)], capture_output=True, text=True)
    if result.returncode:
        raise Failure(f'rojo build falhou (código {result.returncode}):\n{result.stdout}{result.stderr}')
    return output


def multipart(fields: list[tuple[str, str, bytes, str | None]]) -> tuple[bytes, str]:
    """Corpo multipart/form-data: (nome, arquivo ou '', conteúdo, tipo)."""
    boundary = uuid.uuid4().hex
    parts: list[bytes] = []
    for name, filename, content, kind in fields:
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else '')
        header = f'--{boundary}\r\nContent-Disposition: {disposition}\r\n'
        if kind:
            header += f'Content-Type: {kind}\r\n'
        parts.append(header.encode() + b'\r\n' + content + b'\r\n')
    parts.append(f'--{boundary}--\r\n'.encode())
    return b''.join(parts), f'multipart/form-data; boundary={boundary}'


def save_version(config: Mapping[str, str], place_file: Path) -> str:
    """Envia o `.rbxl` como versão salva, não publicada, e devolve o número da versão."""
    meta = json.dumps({'assetId': int(config['place']), 'assetType': 'Place', 'published': False})
    body, kind = multipart(
        [
            ('request', '', meta.encode(), None),
            ('fileContent', place_file.name, place_file.read_bytes(), 'application/octet-stream'),
        ]
    )
    try:
        operation = request('PATCH', f'{API}/assets/v1/assets/{config["place"]}', config['key'], body, kind)
        while not operation.get('done'):
            time.sleep(POLL_INTERVAL)
            operation = request('GET', f'{API}/assets/v1/{operation["path"]}', config['key'])
    except urllib.error.HTTPError as error:
        raise http_error(error, 'Envio da place de teste') from None
    except KeyError:
        raise Failure('Operação de envio sem path') from None
    if 'error' in operation:
        raise Failure(f'Envio da place de teste falhou: {operation["error"]}')
    revision = str((operation.get('response') or {}).get('revisionId') or '')
    if not revision.isdigit():
        raise Failure('Envio da place de teste sem número de versão (revisionId)')
    return revision


def create_task(config: Mapping[str, str], version: str, script: str) -> dict[str, Any]:
    url = (
        f'{API}/cloud/v2/universes/{config["universe"]}/places/{config["place"]}'
        f'/versions/{version}/luau-execution-session-tasks'
    )
    body = json.dumps({'script': script, 'timeout': f'{config["timeout"]}s'}).encode()
    for attempt in range(CREATE_RETRIES):
        try:
            return request('POST', url, config['key'], body)
        except urllib.error.HTTPError as error:
            if error.code != 429 or attempt == CREATE_RETRIES - 1:
                raise http_error(error, 'Criação da tarefa de Luau Execution') from None
            time.sleep(2**attempt)
    raise AssertionError('o laço retorna ou falha')


def wait_task(config: Mapping[str, str], task: Mapping[str, Any]) -> dict[str, Any]:
    path = str(task.get('path') or '')
    if not path:
        raise Failure('Tarefa de Luau Execution sem path')
    current = dict(task)
    deadline = time.monotonic() + int(config['timeout']) + 300
    while current.get('state') not in FINAL_STATES:
        if time.monotonic() > deadline:
            raise Failure(f'Tarefa {path} não terminou a tempo (estado {current.get("state")})')
        time.sleep(POLL_INTERVAL)
        try:
            current = request('GET', f'{API}/cloud/v2/{path}', config['key'])
        except urllib.error.HTTPError as error:
            raise http_error(error, 'Consulta da tarefa') from None
    return current


def print_logs(config: Mapping[str, str], path: str) -> None:
    """Mostra o que o script imprimiu; os logs são diagnóstico e nunca decidem o resultado."""
    try:
        data = request('GET', f'{API}/cloud/v2/{path}/logs', config['key'])
    except (urllib.error.URLError, Failure, ValueError) as error:
        print(f'Logs indisponíveis: {error}', file=sys.stderr)
        return
    for entry in data.get('luauExecutionSessionTaskLogs') or []:
        for message in entry.get('messages') or []:
            print(message)


def verdict(task: Mapping[str, Any]) -> tuple[bool, str]:
    state = task.get('state')
    if state != 'COMPLETE':
        error = task.get('error') or {}
        return False, f'Tarefa terminou em {state}: {error.get("code", "")} {error.get("message", "")}'.strip()
    results = (task.get('output') or {}).get('results') or []
    first = results[0] if results else None
    if not isinstance(first, dict) or not isinstance(first.get('ok'), bool):
        return False, 'O script de testes não devolveu { ok = boolean, summary = string }'
    return first['ok'], str(first.get('summary') or ('testes passaram' if first['ok'] else 'testes falharam'))


def main(env: Mapping[str, str] | None = None) -> int:
    try:
        config = settings(os.environ if env is None else env)
        script_path = Path(config['script'])
        if not script_path.is_file():
            raise Failure(f'Script de testes não encontrado: {script_path}')
        script = script_path.read_text(encoding='utf-8')
        with tempfile.TemporaryDirectory(prefix='contracanto-roblox-') as folder:
            place_file = build(config['project'], Path(folder))
            version = save_version(config, place_file)
        print(f'Versão {version} salva na place de teste {config["place"]}')
        task = wait_task(config, create_task(config, version, script))
        print_logs(config, str(task.get('path')))
        passed, summary = verdict(task)
    except urllib.error.URLError as error:
        print(f'Erro de rede: {error.reason}', file=sys.stderr)
        return 1
    except Failure as error:
        print(f'Erro: {error}', file=sys.stderr)
        return 1
    print(('OK: ' if passed else 'FALHOU: ') + summary)
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
