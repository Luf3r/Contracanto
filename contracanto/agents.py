"""Chamadas aos CLIs externos: Antigravity implementa e corrige, Claude revisa."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import logging
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import config, gitops, process, usage
from .errors import RecoveryRequired, RunCancelled, describe, tag
from .plan import Task
from .state import RunContext, StopSignal, queued

log = logging.getLogger('contracanto')

# Guia do executor, igual para o agy e o Codex e para qualquer repositório: vai em todo
# pedido de implementação e de correção, em vez de depender de arquivos do projeto.
EXECUTOR_GUIDE = Path(__file__).with_name('executor.md').read_text(encoding='utf-8')
IMPLEMENT_PROMPT = (
    EXECUTOR_GUIDE + '\n## Pedido\n\nImplemente a tarefa do JSON abaixo seguindo este guia. O JSON traz a tarefa, o '
    'contexto do plano, o comando de testes (`test_command`) e, quando a base já falha, `base_tests`.\n'
)
REPAIR_PROMPT = (
    EXECUTOR_GUIDE + '\n## Pedido\n\nCorrija a tarefa do JSON abaixo considerando a revisão (`review`), seguindo a '
    'seção "Correção depois da revisão" deste guia.\n'
)
REVIEW_PROMPT = (
    'Você é revisor de código. Verifique a task e o diff contra critérios de aceitação. '
    'Testes não executados NÃO equivalem a testes aprovados. Não modifique arquivos. '
    'test_command é a única verificação que rodou, no worktree e na integração: um critério que exige '
    'outra verificação (lint, tipos, build, outro script) não está comprovado pela saída dos testes; '
    'nesse caso rejeite e liste o critério em unverifiable, dizendo qual verificação faltou, '
    'e não em problems. '
    'Separe defeito herdado de defeito da tarefa: o que já existia na base, inclusive as falhas de '
    'base_test_output quando presente, não impede a aprovação, salvo quando a tarefa pede para corrigir; '
    'liste esses pontos em inherited, não em problems. '
    'Responda SOMENTE com um objeto JSON, sem texto antes ou depois, no formato '
    '{"verdict": "APPROVED" ou "REJECTED", "summary": "uma frase", '
    '"problems": ["cada problema da tarefa que impede a aprovação"], '
    '"unverifiable": ["cada critério que test_command não comprova, e a verificação que faltou"], '
    '"inherited": ["cada problema que já existia na base"]}.\n'
)
# Guia do playtester: jogar só os passos pedidos, sem editar nada, e responder com um veredito.
PLAYTESTER_GUIDE = Path(__file__).with_name('playtester.md').read_text(encoding='utf-8')
PLAYTEST_PROMPT = (
    PLAYTESTER_GUIDE + '\n## Pedido\n\nJogue os passos de `playtest` da tarefa do JSON abaixo, no commit `commit` '
    'já sincronizado com o Studio, e responda só com o objeto JSON do veredito.\n'
)
VERDICTS = ('APPROVED', 'REJECTED')
COMMIT_SUBJECT_LENGTH = 72
# Latin-1 é um mapeamento reversível mesmo para um patch com codificações misturadas.
PATCH_ENCODINGS = ('utf-8', 'cp1252', 'latin-1')


@dataclass(frozen=True)
class Verdict:
    approved: bool
    text: str
    problems: tuple[str, ...] = ()
    # Critérios que o comando de testes não comprova; sozinhos, não são defeito do código.
    unverifiable: tuple[str, ...] = ()


class ReviewResult(tuple[bool, str]):
    """Aprovação e parecer de uma revisão, desempacotáveis como um par.

    `unverifiable_only` diz que a única razão da rejeição foram critérios que o comando de
    testes não comprova, com os testes passando: a tarefa precisa de outro critério ou de
    outro comando, não de mais uma correção.
    """

    unverifiable_only: bool

    def __new__(cls, approved: bool, feedback: str, unverifiable_only: bool = False) -> ReviewResult:
        result = super().__new__(cls, (approved, feedback))
        result.unverifiable_only = unverifiable_only
        return result


def _items(value: object) -> tuple[str, ...]:
    """Itens não vazios de um campo do veredito, que o revisor pode mandar como texto ou lista."""
    values = [value] if isinstance(value, str) else (value if isinstance(value, list) else [])
    return tuple(text for item in values if (text := str(item).strip()))


def _verdict_object(response: str) -> dict | None:
    """Primeiro objeto JSON com `verdict` na resposta, mesmo cercado de texto ou de cercas de código."""
    decoder = json.JSONDecoder()
    position = response.find('{')
    while position != -1:
        try:
            value, _ = decoder.raw_decode(response, position)
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict) and 'verdict' in value:
            return value
        position = response.find('{', position + 1)
    return None


def parse_verdict(response: str) -> Verdict:
    """Interpreta a resposta do revisor, um objeto JSON com `verdict`; na dúvida, rejeita."""
    response = response.strip()
    data = _verdict_object(response)
    if data is None:
        return Verdict(False, 'REJECTED\nResposta do revisor sem veredito reconhecível:\n' + response)
    verdict = str(data.get('verdict', '')).strip().upper()
    if verdict not in VERDICTS:
        return Verdict(False, f'REJECTED\nVeredito desconhecido {data.get("verdict")!r}:\n' + response)
    lines = [verdict]
    if summary := str(data.get('summary') or '').strip():
        lines.append(summary)
    problems = _items(data.get('problems'))
    lines.extend(f'- {problem}' for problem in problems)
    unverifiable = _items(data.get('unverifiable'))
    lines.extend(f'- não comprovado pelos testes: {item}' for item in unverifiable)
    lines.extend(f'- herdado da base: {item}' for item in _items(data.get('inherited')))
    return Verdict(verdict == 'APPROVED', '\n'.join(lines), problems, unverifiable)


@dataclass(frozen=True)
class BaseTests:
    """Resultado dos testes na base do lote, antes de qualquer alteração."""

    returncode: int
    output: str


class InheritedFailure(RuntimeError):
    """Os testes já falhavam na base e continuam falhando: revisão e correções não ajudam."""

    contracanto_category = 'inherited_base'


@dataclass
class Artifact:
    """Commit candidato de uma tarefa e o worktree onde ele foi produzido."""

    task: Task
    worktree: str
    report: str
    commit: str | None = None
    branch: str | None = None
    context: str = ''
    # Presente quando os testes já falhavam na base, antes da implementação.
    base_failure: BaseTests | None = None

    @property
    def candidate(self) -> str:
        if self.commit is None:
            raise RuntimeError(f'Tarefa {self.task["id"]} sem commit candidato')
        return self.commit


def _test_command(ctx: RunContext) -> dict[str, list[str]]:
    """O comando que o revisor e a integração vão rodar, para o executor rodar o mesmo."""
    return {'test_command': list(ctx.tests)} if ctx.tests else {}


def _with_payload(instructions: str, payload: dict) -> str:
    return instructions + json.dumps(payload, ensure_ascii=False)


def parse_agy_output(stdout: str) -> str:
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    results = [event['result'] for event in events if event.get('event') == 'result']
    if len(results) != 1:
        raise tag(RuntimeError('Antigravity não retornou exatamente um resultado terminal'), 'executor_error')
    result = results[0]
    if result.get('status') != 'SUCCESS':
        message = f'Antigravity: {result.get("status")}: {result.get("error", "")}'
        raise tag(RuntimeError(message), 'executor_error')
    return str(result.get('response', ''))


def parse_claude_output(stdout: str) -> str:
    data = json.loads(stdout)
    if data.get('is_error'):
        raise RuntimeError('Claude retornou erro')
    result = data.get('result', '')
    if isinstance(result, list):
        return '\n'.join(item.get('text', '') for item in result if isinstance(item, dict))
    return str(result)


def worktree_signature(wt: str | Path) -> tuple[Any, ...]:
    """Arquivos alterados no worktree, com tamanho e horário: muda sempre que o executor escreve."""
    try:
        entries = []
        for name in gitops.changed_files(wt):
            path = Path(wt) / name
            info = path.stat() if path.exists() else None
            entries.append((name, info.st_size if info else None, info.st_mtime_ns if info else None))
        return tuple(entries)
    except Exception as error:  # Uma consulta que falha não pode encerrar o executor por si só.
        return ('erro', describe(error))


def idle_watch(wt: str | Path) -> process.IdleWatch | None:
    if not config.AGENT_IDLE_TIMEOUT:
        return None
    return process.IdleWatch(
        config.AGENT_IDLE_TIMEOUT,
        lambda: worktree_signature(wt),
        min(config.IDLE_POLL_INTERVAL, config.AGENT_IDLE_TIMEOUT),
    )


def run_agy(prompt: str, wt: str | Path, stop: StopSignal | None = None) -> str:
    # NDJSON pela entrada padrão evita o limite da linha de comando do Windows, inclusive nas correções.
    payload = json.dumps({'event': 'user', 'message': {'content': prompt}}, ensure_ascii=False) + '\n'
    result = process.run(
        [
            'agy',
            '--input-format',
            'stream-json',
            '--output-format',
            'stream-json',
            '--sandbox',
            '--mode',
            'auto',
            '--print-timeout',
            config.AGENT_PRINT_TIMEOUT,
            *(['--model', config.AGENT_MODEL] if config.AGENT_MODEL else []),
        ],
        cwd=wt,
        timeout=config.AGENT_TIMEOUT,
        input_data=payload,
        stop=stop,
        idle=idle_watch(wt),
        env_remove=config.SECRET_ENV,
    )
    if warning := result.stderr.strip():
        # O agy avisa pelo stderr, por exemplo quando ignora uma opção que a conta não permite.
        log.info('stderr do agy: %s', warning[-config.ERROR_TAIL :])
    # Registrado antes do parsing: uma chamada que termina com erro também gastou tokens.
    used = usage.from_agy(result.stdout)
    if used is not None and not used.model and config.AGENT_MODEL:
        used = dataclasses.replace(used, model=config.AGENT_MODEL)
    usage.record('executor', used)
    return parse_agy_output(result.stdout)


def codex_command(wt: str | Path) -> list[str]:
    """Argumentos do `codex exec`, sem a configuração do usuário e sem rede.

    `--ignore-user-config` deixa de fora plugins, skills e hooks do `~/.codex`, que quase
    dobravam o contexto, mas também a política de aprovação e o sandbox do Windows: sem
    `approval_policy="never"` todo comando é recusado, e sem `windows.sandbox="elevated"` o
    worktree fica somente leitura. O login continua valendo.
    """
    args = [
        config.CODEX_PATH,
        'exec',
        '--json',
        '--sandbox',
        'workspace-write',
        '--ephemeral',
        '--ignore-user-config',
        '-c',
        'approval_policy="never"',
    ]
    if sys.platform == 'win32':
        args += ['-c', 'windows.sandbox="elevated"']
    if config.AGENT_MODEL:
        args += ['--model', config.AGENT_MODEL]
    if config.AGENT_EFFORT:
        args += ['-c', f'model_reasoning_effort="{config.AGENT_EFFORT}"']
    return [*args, '-C', str(wt), '-']


def _codex_failure(events: list[dict[str, Any]]) -> str | None:
    for event in reversed(events):
        if event.get('type') == 'turn.failed':
            return str((event.get('error') or {}).get('message') or 'turn.failed')
        if event.get('type') == 'error':
            return str(event.get('message') or 'error')
    return None


def _codex_events(stdout: str) -> list[dict[str, Any]]:
    events = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            raise tag(RuntimeError(f'Codex: linha que não é JSON na saída: {line[:200]}'), 'executor_error') from None
        if isinstance(event, dict):
            events.append(event)
    return events


def parse_codex_output(stdout: str) -> str:
    """Relatório do Codex: a última mensagem do agente no turno concluído."""
    events = _codex_events(stdout)
    if any(event.get('type') == 'turn.failed' for event in events):
        raise tag(RuntimeError(f'Codex: {_codex_failure(events)}'), 'executor_error')
    if not any(event.get('type') == 'turn.completed' for event in events):
        # Um evento `error` antes de um turno concluído é aviso; sem o turno, é a causa.
        reason = _codex_failure(events) or 'saída sem turn.completed'
        raise tag(RuntimeError(f'Codex não concluiu o turno: {reason}'), 'executor_error')
    messages = [
        str(event['item'].get('text') or '')
        for event in events
        if event.get('type') == 'item.completed'
        and isinstance(event.get('item'), dict)
        and event['item'].get('type') == 'agent_message'
    ]
    return messages[-1] if messages else ''


def run_codex(prompt: str, wt: str | Path, stop: StopSignal | None = None) -> str:
    result = process.run(
        codex_command(wt),
        cwd=wt,
        timeout=config.AGENT_TIMEOUT,
        input_data=prompt,
        stop=stop,
        check=False,
        idle=idle_watch(wt),
        env_remove=config.SECRET_ENV,
    )
    if warning := result.stderr.strip():
        # Comandos recusados pelo sandbox e erros de ferramenta aparecem só no stderr.
        log.info('stderr do codex: %s', warning[-config.ERROR_TAIL :])
    usage.record('executor', usage.from_codex(result.stdout, config.AGENT_MODEL))
    if result.returncode:
        try:
            detail = _codex_failure(_codex_events(result.stdout))
        except RuntimeError:
            detail = None
        message = f'codex terminou com código {result.returncode}: {detail or result.stderr[-config.ERROR_TAIL :]}'
        raise tag(RuntimeError(message), 'executor_error')
    return parse_codex_output(result.stdout)


def run_agent(prompt: str, wt: str | Path, stop: StopSignal | None = None) -> str:
    """Chama o executor configurado em CONTRACANTO_EXECUTOR."""
    if config.EXECUTOR == 'codex':
        return run_codex(prompt, wt, stop)
    return run_agy(prompt, wt, stop)


def executor_cli() -> str:
    """Executável que a pré-checagem procura para o executor configurado."""
    return config.CODEX_PATH if config.EXECUTOR == 'codex' else 'agy'


# Modelos do agy por instante da consulta; `agy models` consulta a rede, então a lista é reaproveitada.
_models: tuple[float, frozenset[str]] | None = None
MODELS_CACHE_SECONDS = 600


def available_models() -> frozenset[str] | None:
    """Ids que `agy models` lista, ou None quando a lista não pôde ser obtida."""
    global _models
    if _models is not None and time.monotonic() - _models[0] < MODELS_CACHE_SECONDS:
        return _models[1]
    try:
        result = process.run(
            ['agy', 'models'], timeout=config.MODELS_TIMEOUT, check=False, env_remove=config.SECRET_ENV
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    # Uma linha por modelo, no formato "id<TAB>nome"; as demais são mensagens de progresso.
    ids = frozenset(line.split('\t', 1)[0].strip() for line in result.stdout.splitlines() if '\t' in line)
    if not ids:
        return None
    _models = (time.monotonic(), ids)
    return ids


def check_model() -> None:
    """Recusa um CONTRACANTO_AGENT_MODEL que o agy não oferece; sem a lista, não bloqueia.

    O Codex não lista modelos; um nome errado aparece no erro da primeira chamada.
    """
    model = config.AGENT_MODEL
    if not model or config.EXECUTOR != 'agy':
        return
    models = available_models()
    if models is not None and model not in models:
        message = (
            f'Modelo do executor {model!r} não está em `agy models`; '
            f'ajuste {config.ENV_PREFIX}AGENT_MODEL. Disponíveis: {", ".join(sorted(models))}'
        )
        raise tag(RuntimeError(message), 'tooling')


def make_worktree(ctx: RunContext, task: Task, base: str) -> Path:
    # Fora do repositório: ferramentas que varrem a árvore a partir da raiz, como test runners
    # e linters com globs amplos, não podem enxergar as cópias das outras tarefas.
    location = ctx.ws.worktree_dir(ctx.run_id) / f'wt-{task["id"]}'
    if location.exists():
        raise RuntimeError(f'Worktree já existe: {location}; verifique antes de limpar')
    branch = f'agent/{task["id"]}-{uuid.uuid4().hex[:12]}'
    location.parent.mkdir(parents=True, exist_ok=True)
    gitops.git('worktree', 'add', '-b', branch, str(location), base, cwd=ctx.root)
    return location


def prepare_worktree(ctx: RunContext, wt: Path, base: str, branch: str) -> None:
    """Roda o comando de preparação, que só pode criar arquivos ignorados pelo Git."""
    if not ctx.setup:
        return
    result = process.run(ctx.setup, cwd=wt, timeout=config.SETUP_TIMEOUT, check=False, stop=ctx.stop)
    if result.returncode:
        output = (result.stdout + '\n' + result.stderr)[-config.ERROR_TAIL :]
        raise tag(RuntimeError(f'Preparação do worktree falhou (código {result.returncode}): {output}'), 'tooling')
    gitops.check_checkout(wt, base, branch)
    changed = gitops.changed_files(wt)
    if changed:
        message = f'Preparação do worktree alterou arquivos não ignorados, por exemplo {changed[0]}'
        raise tag(RuntimeError(message), 'tooling')


def call_agent(ctx: RunContext, task: Task, prompt: str, wt: Path, expected_head: str, branch: str | None) -> str:
    """Chama o executor e repete a chamada quando ela falha sem deixar o estado incerto."""
    for attempt in range(config.AGENT_RETRIES + 1):
        try:
            return run_agent(prompt, wt, ctx.stop)
        except (RecoveryRequired, RunCancelled):
            raise
        except (RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
            if attempt == config.AGENT_RETRIES:
                # Um erro do executor sem categoria própria, como uma saída com código diferente de zero.
                if not isinstance(error, subprocess.TimeoutExpired):
                    tag(error, 'executor_error')
                raise
            # O que o agente já escreveu fica para a nova tentativa, desde que a
            # branch e o commit do worktree continuem os esperados.
            gitops.check_checkout(wt, expected_head, branch)
            log.info(
                '%s: chamada ao %s falhou (%s); nova tentativa %d de %d',
                task['id'],
                config.EXECUTOR,
                describe(error).splitlines()[0][:200],
                attempt + 1,
                config.AGENT_RETRIES,
            )
    raise AssertionError('o laço retorna ou propaga o erro')


def commit_message(ctx: RunContext, task: Task) -> str:
    """Mensagem do commit candidato, que a integração leva para a branch de destino."""
    task_id = task['id']
    summary = ' '.join(task['description'].split())
    room = COMMIT_SUBJECT_LENGTH - len(task_id) - 2
    if len(summary) > room:
        summary = summary[: room - 1].rstrip() + '…'
    return f'{task_id}: {summary}\n\nTarefa {task_id} da execução {ctx.run_id[:12]} do Contracanto.'


def base_tests(ctx: RunContext, wt: Path, base: str, branch: str) -> BaseTests | None:
    """Testa a base uma vez por lote, no primeiro worktree preparado sobre ela.

    O resultado separa o que a base já traz de quebrado do que a tarefa introduz.
    """
    tests = ctx.tests
    if not tests:
        return None

    def compute() -> BaseTests:
        with ctx.test_slot():
            result = gitops.run_tests(tests, wt, base, expected_branch=branch, stop=ctx.stop)
        output = (result.stdout + '\n' + result.stderr)[-config.TEST_OUTPUT_TAIL :]
        outcome = f'falharam (código {result.returncode})' if result.returncode else 'passaram'
        log.info('Testes da base %s: %s', base[:12], outcome)
        return BaseTests(result.returncode, output)

    baseline: BaseTests = ctx.baseline(base, compute)
    return baseline


def run_executor(ctx: RunContext, task: Task, base: str, context: str) -> Artifact:
    ctx.stop.check()
    wt = make_worktree(ctx, task, base)
    branch = gitops.branch_ref(wt)
    prepare_worktree(ctx, wt, base, branch)
    baseline = base_tests(ctx, wt, base, branch)
    failure = baseline if baseline is not None and baseline.returncode else None
    payload: dict[str, Any] = {'task': task, 'context': context, **_test_command(ctx)}
    if failure is not None:
        payload['base_tests'] = {'exit_code': failure.returncode, 'output': failure.output}
    prompt = _with_payload(IMPLEMENT_PROMPT, payload)
    report = call_agent(ctx, task, prompt, wt, base, branch)
    gitops.check_checkout(wt, base, branch)
    gitops.check_scope(task, wt, base)
    if not gitops.changed_files(wt):
        # O relatório costuma explicar a recusa; sem ele, o motivo fica só no log do executor.
        message = f'O executor não alterou arquivos em {task["id"]}. Relatório do executor:\n' + (
            report.strip()[-config.ERROR_TAIL :] or '(vazio)'
        )
        raise tag(RuntimeError(message), 'executor_noop')
    gitops.commit_all(wt, commit_message(ctx, task))
    return Artifact(
        task=task,
        worktree=str(wt),
        report=report,
        commit=gitops.head(wt),
        branch=branch,
        context=context,
        base_failure=failure,
    )


def repair(ctx: RunContext, artifact: Artifact, base: str, context: str, feedback: str) -> None:
    """Pede a correção e substitui o candidato por um único commit sobre a base."""
    task = artifact.task
    wt = Path(artifact.worktree)
    payload = {'task': task, 'context': context, **_test_command(ctx), 'review': feedback}
    prompt = _with_payload(REPAIR_PROMPT, payload)
    correction = call_agent(ctx, task, prompt, wt, artifact.candidate, artifact.branch)
    artifact.report += '\nCorreção: ' + correction
    gitops.check_checkout(wt, artifact.candidate, artifact.branch)
    gitops.check_scope(task, wt, base)
    if gitops.changed_files(wt):
        gitops.commit_all(wt, f'correção de {task["id"]}')
        # A integração aplica um commit só: a sequência inteira vira um squash sobre a base.
        gitops.git('reset', '--soft', base, cwd=wt)
        gitops.commit_staged(wt, commit_message(ctx, task))
        artifact.commit = gitops.head(wt)


def _decode_patch(patch: bytes) -> tuple[str, str]:
    for encoding in PATCH_ENCODINGS:
        try:
            return patch.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise AssertionError('latin-1 decodifica qualquer sequência de bytes')


def review(
    artifact: Artifact,
    test_command: Sequence[str],
    stop: StopSignal | None = None,
    test_slots: threading.BoundedSemaphore | None = None,
) -> ReviewResult:
    """Roda os testes no worktree e pede o veredito; aprova apenas com ambos positivos.

    Devolve a aprovação e o parecer, que inclui a saída dos testes quando eles falham. Com
    `test_slots`, os testes esperam uma vaga da execução (veja `state.queued`).
    """
    task = artifact.task
    wt = Path(artifact.worktree)
    head = gitops.head(wt)
    if artifact.commit is not None and artifact.commit != head:
        raise RuntimeError('HEAD do worktree difere do commit candidato')
    with queued(test_slots, stop):
        test = gitops.run_tests(test_command, wt, head, expected_branch=artifact.branch, stop=stop)
    test_output = (test.stdout + '\n' + test.stderr)[-config.TEST_OUTPUT_TAIL :]
    base = artifact.base_failure
    if test.returncode and base is not None:
        # A aprovação exige testes verdes; com a base vermelha, nem revisão nem correção ajudam.
        raise InheritedFailure(
            f'Os testes já falhavam na base (código {base.returncode}) e continuam falhando no worktree '
            f'(código {test.returncode}). Corrija a base antes, com uma tarefa própria, ou ajuste o comando '
            f'de testes.\nSaída na base:\n{base.output[-config.ERROR_TAIL :]}'
            f'\nSaída no worktree:\n{test_output[-config.ERROR_TAIL :]}'
        )
    summary = gitops.git('show', '--format=medium', '--stat', gitops.ALL_SUBMODULES, 'HEAD', cwd=wt).stdout
    patch_bytes = gitops.git(
        'show',
        '--format=',
        '--binary',
        '--no-textconv',
        '--no-ext-diff',
        gitops.ALL_SUBMODULES,
        'HEAD',
        cwd=wt,
        output='binary',
    ).stdout
    patch, encoding = _decode_patch(patch_bytes)
    if len(patch) > config.REVIEW_PATCH_LIMIT:
        message = (
            f'Patch de {len(patch)} caracteres excede o limite de revisão ({config.REVIEW_PATCH_LIMIT}); '
            f'divida a tarefa ou ajuste {config.ENV_PREFIX}REVIEW_PATCH_LIMIT'
        )
        raise tag(RuntimeError(message), 'patch_too_large')
    prompt = _with_payload(
        REVIEW_PROMPT,
        {
            'task': task,
            'context': artifact.context,
            'diff_summary': summary,
            'patch': patch,
            'patch_encoding': encoding,
            'executor_report': artifact.report,
            'test_command': list(test_command),
            'test_exit_code': test.returncode,
            'test_output': test_output,
            **({'base_test_exit_code': base.returncode, 'base_test_output': base.output} if base is not None else {}),
        },
    )
    # Fora do worktree: o revisor recebe tudo pelo pedido e não deve carregar as instruções
    # que o projeto revisado guarda para outros papéis, como o CLAUDE.md do arquiteto.
    with tempfile.TemporaryDirectory(prefix='contracanto-review-') as neutral, _reviewer_errors():
        response = process.run(
            [
                'claude',
                '-p',
                '--model',
                config.REVIEW_MODEL,
                '--output-format',
                'json',
                '--max-turns',
                '1',
                '--tools',
                '',
                '--strict-mcp-config',
            ],
            cwd=neutral,
            timeout=config.REVIEW_TIMEOUT,
            input_data=prompt,
            stop=stop,
            env_remove=config.SECRET_ENV,
        )
        usage.record('reviewer', usage.from_claude(response.stdout))
        verdict = parse_verdict(parse_claude_output(response.stdout))
    feedback = verdict.text
    if test.returncode:
        feedback += f'\nTestes do worktree falharam (código {test.returncode}):\n{test_output}'
    passed = test.returncode == 0
    unverifiable_only = passed and not verdict.approved and bool(verdict.unverifiable) and not verdict.problems
    return ReviewResult(verdict.approved and passed, feedback, unverifiable_only)


@contextlib.contextmanager
def _reviewer_errors() -> Iterator[None]:
    """Marca como falha do revisor o erro da chamada ao claude ou da leitura da resposta."""
    try:
        yield
    except (RuntimeError, ValueError) as error:
        tag(error, 'reviewer_error')
        raise


def playtest_command() -> list[str]:
    """Linha do `claude -p` do playtester: só o servidor MCP configurado e só as ferramentas de jogo."""
    mcp_config = Path(config.PLAYTEST_MCP_CONFIG).expanduser().resolve()
    return [
        'claude',
        '-p',
        '--model',
        config.PLAYTEST_MODEL,
        '--output-format',
        'json',
        '--max-turns',
        str(config.PLAYTEST_MAX_TURNS),
        '--tools',
        '',
        '--mcp-config',
        str(mcp_config),
        '--strict-mcp-config',
        '--allowedTools',
        ','.join(config.PLAYTEST_TOOLS),
    ]


def playtest(task: Task, commit: str, stop: StopSignal | None = None) -> str:
    """Pede ao playtester que jogue os passos da tarefa no Studio e devolve o parecer aprovado.

    Uma reprovação vira um erro `playtest_rejected` com o parecer; uma resposta sem veredito
    reconhecível, ou um erro do CLI, vira `playtest_error`. Na dúvida, nunca aprova.
    """
    payload = {
        'task': {key: task[key] for key in ('id', 'description', 'acceptance') if key in task},
        'playtest': list(task.get('playtest') or []),
        'commit': commit,
    }
    prompt = _with_payload(PLAYTEST_PROMPT, payload)
    # Fora do repositório, como o revisor: tudo o que ele precisa chega pelo pedido e pelo Studio.
    with tempfile.TemporaryDirectory(prefix='contracanto-playtest-') as neutral:
        try:
            response = process.run(
                playtest_command(),
                cwd=neutral,
                timeout=config.PLAYTEST_TIMEOUT,
                input_data=prompt,
                stop=stop,
                env_remove=config.SECRET_ENV,
            )
            usage.record('playtester', usage.from_claude(response.stdout))
            answer = parse_claude_output(response.stdout).strip()
        except (RuntimeError, ValueError) as error:
            tag(error, 'playtest_error')
            raise
    if _verdict_object(answer) is None:
        message = 'Resposta do playtester sem veredito reconhecível:\n' + answer[-config.ERROR_TAIL :]
        raise tag(RuntimeError(message), 'playtest_error')
    verdict = parse_verdict(answer)
    if not verdict.approved:
        raise tag(RuntimeError('Playtest reprovado:\n' + verdict.text), 'playtest_rejected')
    return verdict.text
