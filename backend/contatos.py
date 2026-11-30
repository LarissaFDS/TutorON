"""Controle da equipe: com quem já falamos para pedir feedback (caixinha no painel /admin).

Com o Supabase ligado, fica na tabela `feedback_contatos` (docs/supabase/schema.sql): todo administrador,
em qualquer servidor, vê as mesmas marcações. Sem banco, cai num JSON pequeno na pasta de dados.
Tamanho: uma linha curta por pessoa marcada (poucos KB no total), cabe folgado no plano grátis.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)
TABELA = "feedback_contatos"


class Contatos:
    def __init__(self, arquivo: Path, banco=None):
        self.arquivo = arquivo
        self.banco = banco
        self._trava = threading.Lock()

    def _ler(self) -> dict:
        try:
            return json.loads(self.arquivo.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def todos(self) -> dict[str, dict]:
        if self.banco:
            try:
                linhas = self.banco.selecionar(TABELA, {"select": "quem,por,em"})
                return {r["quem"]: {"por": r.get("por"), "em": r.get("em")} for r in linhas}
            except Exception as exc:  # noqa: BLE001
                logger.warning("Marcações de feedback não lidas do banco: %s", exc)
                return {}
        with self._trava:
            return self._ler()

    def marcar(self, quem: str, feito: bool, por: str | None) -> dict | None:
        """Grava (ou apaga) a marcação. Com banco, erro sobe para o painel avisar que não salvou."""
        linha = {"por": por, "em": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if self.banco:
            if feito:
                self.banco.inserir_agora(TABELA, {"quem": quem, **linha}, upsert="quem")
            else:
                self.banco.apagar(TABELA, {"quem": "eq." + quem})
            return linha if feito else None
        with self._trava:
            dados = self._ler()
            if feito:
                dados[quem] = linha
            else:
                dados.pop(quem, None)
            self.arquivo.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.arquivo.with_suffix(".tmp")
            tmp.write_text(json.dumps(dados, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.arquivo)
            return dados.get(quem)
