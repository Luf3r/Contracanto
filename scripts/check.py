"""Roda a verificação da CI em um comando só, na ordem do AGENTS.md.

Uso: python scripts/check.py [FILTRO ...]

Os passos são `ruff check .`, `ruff format --check .`, `mypy` e `scripts/run_tests.py`, todos
com o interpretador que executou este script e a partir da raiz do repositório que o contém.
O primeiro passo que falha encerra a verificação com o código de saída dele. Os FILTROS vão
para `scripts/run_tests.py`. Nada é corrigido nem formatado: só os caches ignorados pelo Git
são gravados.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

STEPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('ruff check', ('-m', 'ruff', 'check', '.')),
    ('ruff format --check', ('-m', 'ruff', 'format', '--check', '.')),
    ('mypy', ('-m', 'mypy')),
    ('testes', ('scripts/run_tests.py',)),
)


def commands(filters: Sequence[str] = ()) -> list[tuple[str, list[str]]]:
    """Os passos, na ordem, com o interpretador atual; os filtros vão só para os testes."""
    result = [(label, [sys.executable, *args]) for label, args in STEPS]
    result[-1][1].extend(filters)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    filters = list(sys.argv[1:] if argv is None else argv)
    for label, command in commands(filters):
        print(f'==> {label}', flush=True)
        code = subprocess.run(command, cwd=ROOT).returncode
        if code:
            print(f'Verificação interrompida: {label} falhou (código {code})', flush=True)
            return code
    print('Verificação completa: tudo verde', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
