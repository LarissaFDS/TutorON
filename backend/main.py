"""Servidor do TutorON: site único com modo Tutor e modo Validação A/B.

Rotas públicas (podem ser acessadas pela internet via túnel):

    GET  /                    site (modo Tutor e modo Validação)
    GET  /demo                demonstração do tutor socrático (respostas gravadas, sem IA)
    POST /api/perguntar       modo Tutor (socrático): cria a tarefa e responde na hora com o id
    GET  /api/ajudas          tipos de ajuda do modo Tutor e se há animações
    POST /api/foto            lê a foto do papel (o aluno confere antes de perguntar)
    POST /api/animar          animação Manim da dúvida (protótipo)
    GET  /api/animacoes/{id}.mp4  vídeo gerado
    POST /api/comparar        modo Validação: cria a tarefa que gera as respostas A e B (cegas)
    GET  /api/tarefas/{id}    andamento da tarefa (o site consulta a cada segundo)
    POST /api/feedback        "ajudou?" / "tem erro" de uma resposta do modo Tutor
    POST /api/avaliar         modo Validação: grava as notas do aluno
    GET  /api/status          modelos disponíveis agora
    GET  /api/disciplinas     disciplinas cadastradas (mesma IA, acervos separados)
    POST /api/v1/questions    compatibilidade com a CLI (frontend/cli.py)

Rotas só desta máquina (bloqueadas quando a requisição vem pelo túnel):

    GET  /resultados          painel com o resumo das avaliações
    GET  /api/resultados      o mesmo resumo em JSON
    POST /api/reiniciar-modelos  libera os modelos em pausa e recarrega o modelo local
"""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from acervo import disciplinas

from . import animacao, cursos, foto, prompts
from . import banco as banco_mod
from .config import Settings, load_settings
from .contas import Contas, token_da_requisicao
from .cota import PLANOS, Cota, estimar_tokens
from .dados import USUARIO, Limitador, Registro, agora
from .llm import LLM, Model
from .resultados import resumo
from .tarefas import Tarefas

logger = logging.getLogger("tutoron.backend")
WEB = Path(__file__).resolve().parent / "web"


class AppStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        resposta = await super().get_response(path, scope)
        if path in ('app.js', 'app.css', 'render.js', 'visuais.js', 'visuais.css', 'shell.js', 'chat.css', 'conta.js', 'entrar.js', 'admin.js', 'config.js'):
            resposta.headers['Cache-Control'] = 'no-cache'
        return resposta

MSG_EM_VALIDACAO = ("{nome} ainda está em validação e não está disponível para uso normal. "
                    "Escolha outra disciplina.")
MSG_INDISPONIVEL = "Não conseguimos gerar a resposta agora. Tente de novo em alguns instantes."


# ---------------------------------------------------------------------------
# Esquemas
# ---------------------------------------------------------------------------

def disciplina_cadastrada(valor: str | None) -> str | None:
    """Sem disciplina, vale a padrão (PAA). Disciplina desconhecida é erro do pedido, não do servidor."""
    if valor is None or not valor.strip():
        return None
    if valor.strip().lower() in ('auto', prompts.GERAL_ID):
        return valor.strip().lower()
    try:
        return disciplinas.obter(valor).id
    except KeyError:
        raise ValueError("Disciplina não cadastrada.") from None


class AjudaAnterior(BaseModel):
    ajuda: str = Field(default="auto", max_length=20)
    texto: str = Field(default="", max_length=6000)


class Pergunta(BaseModel):
    pergunta: str = Field(..., min_length=3, max_length=4000)
    contexto: str | None = Field(default=None, max_length=6000)
    disciplina: str | None = Field(default=None, max_length=40)
    # Modo Tutor: tipo de ajuda (prompts.AJUDAS) e a leitura da foto já conferida pelo aluno.
    ajuda: str = Field(default="auto", max_length=20)
    # Leitura dos arquivos anexados (vários: o navegador junta e reparte o espaço entre eles).
    foto: str | None = Field(default=None, max_length=16000)
    # Disciplina da resposta anterior desta conversa: perguntas de continuação ("e o sensor?")
    # não têm sinal próprio e ficavam sem disciplina.
    disciplina_conversa: str | None = Field(default=None, max_length=40)
    # "Ainda não consegui": ajudas anteriores deste exercício e onde o aluno travou.
    historico: list[AjudaAnterior] = Field(default_factory=list, max_length=8)
    travou: str | None = Field(default=None, max_length=1500)
    # Curso e período (disciplinas/cursos.json): contexto para a IA e preferência no roteamento.
    curso: str | None = Field(default=None, max_length=20)
    periodo: int | None = Field(default=None, ge=1, le=12)

    @field_validator("disciplina", "disciplina_conversa")
    @classmethod
    def disciplina_valida(cls, valor: str | None) -> str | None:
        return disciplina_cadastrada(valor)

    @field_validator("pergunta")
    @classmethod
    def nao_vazia(cls, valor: str) -> str:
        if len(valor.strip()) < 3:
            raise ValueError("Escreva a pergunta.")
        return valor.strip()


class LimiteConta(BaseModel):
    limite: int | None = Field(default=None, ge=0, le=100_000_000)  # None = volta ao limite do plano


class RegistroWorker(BaseModel):
    url: str = Field(..., max_length=300, pattern=r"^https://[A-Za-z0-9.-]+(:[0-9]+)?/?$")


class AtivarPlano(BaseModel):
    plano: str = Field(..., max_length=20)
    final_cartao: str = Field(default="", max_length=4, pattern=r"^[0-9]{0,4}$")


class FotoPedido(BaseModel):
    imagem: str = Field(..., min_length=30, max_length=12_000_000)  # data URL (base64)
    disciplina: str | None = Field(default=None, max_length=40)
    observacao: str | None = Field(default=None, max_length=500)

    @field_validator("disciplina")
    @classmethod
    def disciplina_valida(cls, valor: str | None) -> str | None:
        return disciplina_cadastrada(valor)


class NovoNome(BaseModel):
    nome: str = Field(..., min_length=2, max_length=40)


class TrocaSalva(BaseModel):
    p: str = Field(..., max_length=4000)        # pergunta do aluno
    r: str = Field(default="", max_length=20000)  # resposta do tutor (cortada ao gravar)
    a: str = Field(default="", max_length=200)   # nome do arquivo anexado, se houver


class ConversaSalva(BaseModel):
    titulo: str = Field(default="", max_length=120)
    trocas: list[TrocaSalva] = Field(default_factory=list, max_length=200)


class AnexoPedido(BaseModel):
    arquivo: str = Field(..., min_length=30, max_length=21_000_000)  # data URL de PDF (base64)
    nome: str = Field(default="", max_length=200)
    disciplina: str | None = Field(default=None, max_length=40)


class AnimarPedido(BaseModel):
    pergunta: str = Field(..., min_length=3, max_length=4000)
    resposta: str | None = Field(default=None, max_length=12000)
    disciplina: str | None = Field(default=None, max_length=40)
    contexto: str | None = Field(default=None, max_length=6000)
    foto: str | None = Field(default=None, max_length=16000)
    formato: str = Field(default="video", pattern=r"^(video|imagem)$")  # "imagem": só a figura final

    @field_validator("disciplina")
    @classmethod
    def disciplina_valida(cls, valor: str | None) -> str | None:
        return disciplina_cadastrada(valor)


class NovaConta(BaseModel):
    email: str = Field(..., max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    senha: str = Field(..., min_length=8, max_length=72)
    nome: str = Field(..., min_length=2, max_length=60)  # nome de usuário obrigatório (26/11/2026)


class Feedback(BaseModel):
    id: str = Field(..., max_length=40)
    util: bool | None = None
    erro_matematico: bool = False
    comentario: str = Field(default="", max_length=1500)
    tipo: str = Field(default="resposta", pattern=r"^(resposta|leitura|disciplina|conversa)$")
    # Feedback escrito (botão "Deixar feedback" no chat, 26/11/2026). Poucos bytes por linha.
    nota: int | None = Field(default=None, ge=1, le=5)
    disciplina: str = Field(default="", max_length=80)
    ajudou_em: str = Field(default="", max_length=1500)
    sugestao: str = Field(default="", max_length=1500)
    aluno_ic: bool | None = None  # declarado pelo aluno (pode usar e-mail pessoal)
    pergunta: str = Field(default="", max_length=600)  # dúvida da conversa, para o ADM ver sem cruzar tabelas
    rodadas: int | None = Field(default=None, ge=0, le=200)  # "ainda não consegui" antes do feedback


Nota = Field(..., ge=1, le=5)


class NotasLado(BaseModel):
    clareza: int = Nota
    confianca: int = Nota
    utilidade: int = Nota
    erro_matematico: bool = False


class Avaliacao(BaseModel):
    sessao: str = Field(..., max_length=60)
    preferida: Literal["A", "B", "empate"]
    A: NotasLado
    B: NotasLado
    comentario: str = Field(default="", max_length=1500)
    curso: str = Field(default="", max_length=100)
    periodo: str = Field(default="", max_length=30)


class QuestionRequest(BaseModel):
    """Contrato antigo de /api/v1/questions, usado pela CLI."""
    question: str = Field(..., min_length=1, max_length=4000)
    context: str | None = Field(default=None, max_length=8000)
    subject: str | None = Field(default=None, max_length=40)

    @field_validator("subject")
    @classmethod
    def subject_valido(cls, valor: str | None) -> str | None:
        return disciplina_cadastrada(valor)

    @field_validator("question")
    @classmethod
    def question_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question must not be blank")
        return value.strip()


class QuestionResponse(BaseModel):
    answer: str
    source: str
    metadata: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def cliente(request: Request) -> str:
    return (request.headers.get("cf-connecting-ip")
            or request.headers.get("x-forwarded-for", "").split(",")[0].strip()
            or (request.client.host if request.client else "desconhecido"))


def requisicao_local(request: Request) -> bool:
    """Verdadeiro só para quem está nesta máquina. O túnel sempre envia cf-connecting-ip."""
    if request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for"):
        return False
    return bool(request.client and request.client.host in ("127.0.0.1", "::1", "localhost", "testclient"))


def rotulo_modelo(provedor: str, modelo: str) -> str:
    return Model(provedor, modelo).label


# ---------------------------------------------------------------------------
# Aplicação
# ---------------------------------------------------------------------------

def create_app(settings: Settings | None = None, llm: LLM | None = None, warm_up: bool = True) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.llm = llm or LLM(settings)
        app.state.banco = banco_mod.criar(settings)
        app.state.contas = Contas(app.state.banco, settings.supabase_anon_key, settings.admins)
        app.state.registro = Registro(settings.data_dir, app.state.banco)
        app.state.limitador = Limitador(settings.rate_limit_per_10min)
        app.state.limitador_gravacao = Limitador(max(600, 2 * settings.rate_limit_per_10min))
        # Uma rede de faculdade tem muitos alunos no mesmo IP: o limite só barra robôs.
        app.state.limitador_contas = Limitador(60)
        app.state.cota = Cota(settings.data_dir / "cota.json", settings.cota_tokens,
                              settings.cota_janela_h, settings.dev_chave, app.state.banco,
                              settings.cota_convidado if app.state.contas.ativas else None)
        from .contatos import Contatos
        app.state.contatos = Contatos(settings.data_dir / "feedback-contatos.json", app.state.banco)
        app.state.tarefas = Tarefas(app.state.llm, settings, app.state.registro)
        aquecimento = asyncio.create_task(app.state.llm.warm_up()) if warm_up else None
        yield
        if aquecimento:
            aquecimento.cancel()
        await app.state.tarefas.encerrar()
        if app.state.banco:
            app.state.banco.esperar(5)
        if llm is None:
            await app.state.llm.client.aclose()

    app = FastAPI(title="TutorON", version="1.0.0", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", AppStaticFiles(directory=WEB), name="static")

    def limitar(request: Request) -> None:
        if not app.state.limitador.permitir(cliente(request)):
            raise HTTPException(429, "Muitas perguntas em pouco tempo. Aguarde alguns minutos e tente de novo.")

    def conta(request: Request) -> dict | None:
        """Conta logada (Supabase) desta requisição, conferida uma vez e guardada no request."""
        if not hasattr(request.state, "conta"):
            request.state.conta = app.state.contas.usuario(token_da_requisicao(request))
        return request.state.conta

    def usuario(request: Request) -> tuple[str, bool]:
        """(id do usuário, é administrador?). Conta logada = "u:<id>"; convidado = cookie anônimo; sem
        cookie, o IP. Administrador: esta máquina, a chave TUTORON_DEV_CHAVE ou e-mail em TUTORON_ADMINS."""
        c = conta(request)
        dev = (requisicao_local(request) or bool(c and c["admin"]) or app.state.cota.eh_dev(
            request.cookies.get("tutoron_dev") or request.headers.get("x-tutoron-dev")))
        if c:
            return "u:" + c["id"], dev
        return (request.cookies.get("tutoron_id") or "ip:" + cliente(request))[:64], dev

    def exigir_admin(request: Request) -> None:
        if not usuario(request)[1]:
            raise HTTPException(403, "Só administradores.")

    def exigir_cota(request: Request) -> None:
        if settings.exigir_login and app.state.contas.ativas and not conta(request) and not usuario(request)[1]:
            raise HTTPException(401, "Entre com sua conta para usar o TutorON.")
        quem, dev = usuario(request)
        if not app.state.cota.pode(quem, dev):
            s = app.state.cota.situacao(quem)
            if app.state.cota.convidado(quem):
                # 401 leva o site à página de criar conta (app.js).
                raise HTTPException(401, "Você usou o limite de convidado de hoje. Crie uma conta grátis "
                                         "(só e-mail e senha) para continuar com um limite bem maior.")
            import datetime
            renova = datetime.datetime.fromtimestamp(s["renova_em"])
            quando = "amanhã à meia-noite" if s.get("diaria") else "às " + renova.strftime("%H:%M")
            gratis = s["plano"] == "gratis"
            raise HTTPException(402, (f"Você usou todo o limite {'gratuito ' if gratis else ''}de hoje "
                                      f"({s['limite']:,} tokens). Ele renova {quando}.").replace(",", ".")
                                + (" Para continuar agora, conheça os planos." if gratis else ""))

    def modo_de(request: Request) -> str:
        quem, dev = usuario(request)
        return app.state.cota.modo(quem, dev)

    def cobrar_entrada(request: Request, *textos, tipo: str = "pergunta") -> None:
        quem, dev = usuario(request)
        app.state.cota.cobrar(quem, estimar_tokens(*textos), dev, tipo)

    @app.middleware("http")
    async def cookie_convidado(request: Request, call_next):
        # Quem pediu, para gravar junto com perguntas e votos (coleta por aluno). Conferir o token
        # só nas rotas da API: páginas e arquivos estáticos não precisam.
        marca = USUARIO.set(usuario(request)[0] if request.url.path.startswith("/api/") else None)
        try:
            resposta = await call_next(request)
        finally:
            USUARIO.reset(marca)
        if not request.cookies.get("tutoron_id"):
            import secrets as _s
            resposta.set_cookie("tutoron_id", "c_" + _s.token_urlsafe(12), max_age=365 * 86400,
                                httponly=True, samesite="lax")
        return resposta

    def limitar_gravacao(request: Request) -> None:
        if not app.state.limitador_gravacao.permitir(cliente(request)):
            raise HTTPException(429, "Muitos envios em pouco tempo. Aguarde alguns minutos e tente de novo.")

    @app.exception_handler(HTTPException)
    async def erro_http(request: Request, exc: HTTPException):
        return JSONResponse({"erro": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def erro_inesperado(request: Request, exc: Exception):
        logger.exception("Erro inesperado em %s", request.url.path)
        return JSONResponse({"erro": "Erro inesperado no servidor. Tente de novo."}, status_code=500)

    from fastapi.exceptions import RequestValidationError

    @app.exception_handler(RequestValidationError)
    async def erro_validacao(request: Request, exc: RequestValidationError):
        detalhe = exc.errors()[0] if exc.errors() else {}
        campo = ".".join(str(p) for p in detalhe.get("loc", [])[1:])
        return JSONResponse({"erro": f"Dados inválidos ({campo}): {detalhe.get('msg', '')}"}, status_code=422)

    # ------------------------------------------------------------------ páginas
    def base_publica(request: Request) -> str:
        """Endereço absoluto para a pré-visualização do link (og:image precisa de URL completa)."""
        if settings.url_publica:
            return settings.url_publica
        proto = request.headers.get("x-forwarded-proto") or request.url.scheme
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
        proto = proto if proto in ("http", "https") else "https"
        host = host if re.fullmatch(r"[A-Za-z0-9.:\[\]-]{1,255}", host or "") else "localhost"  # nada de aspas no HTML
        return f"{proto}://{host}"

    @app.get("/", include_in_schema=False)
    async def pagina(request: Request) -> Response:
        html = (WEB / "index.html").read_text(encoding="utf-8").replace("{{BASE}}", base_publica(request))
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifesto() -> JSONResponse:
        """Permite "instalar" o TutorON na tela inicial do celular (PWA simples, sem modo offline)."""
        return JSONResponse({
            "name": "TutorON", "short_name": "TutorON", "lang": "pt-BR", "start_url": "/", "display": "standalone",
            "background_color": "#ffffff", "theme_color": "#4D6BFE",
            "description": "Tutor de IA para Engenharia e Ciência da Computação: pistas e perguntas, sem entregar a resposta.",
            "icons": [{"src": "/static/marca/icone-192.png", "sizes": "192x192", "type": "image/png"},
                      {"src": "/static/marca/icone-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}],
        }, media_type="application/manifest+json", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        return FileResponse(WEB / "marca" / "favicon-32.png", media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/demo", include_in_schema=False)
    async def demo() -> FileResponse:
        """Demonstração do tutor socrático com respostas reais gravadas: não chama nenhuma IA."""
        return FileResponse(WEB / "demo.html", headers={"Cache-Control": "no-cache"})

    @app.get('/visuais', include_in_schema=False)
    async def pagina_visuais() -> FileResponse:
        return FileResponse(WEB / 'visuais.html', headers={'Cache-Control': 'no-cache'})

    @app.get('/demo/visuais', include_in_schema=False)
    async def demo_visuais() -> FileResponse:
        return FileResponse(WEB / 'visuais.html', headers={'Cache-Control': 'no-cache'})

    @app.get("/design.css", include_in_schema=False)
    async def design_css() -> Response:
        from design import stylesheet
        return Response(stylesheet(), media_type="text/css; charset=utf-8", headers={"Cache-Control": "no-cache"})

    @app.get("/planos", include_in_schema=False)
    async def pagina_planos() -> Response:
        """Os planos agora abrem como janela dentro do chat."""
        return Response(status_code=307, headers={"Location": "/#planos"})

    @app.get("/api/cota")
    async def api_cota(request: Request) -> dict:
        quem, dev = usuario(request)
        return app.state.cota.situacao(quem, dev) | {"planos": PLANOS}

    # ------------------------------------------------------------------ contas (Supabase)
    @app.get("/api/config")
    async def api_config() -> dict:
        """O que o navegador precisa para o login. A chave pública (anon) pode ir para o navegador;
        a chave de serviço nunca sai do servidor."""
        return {"contas": app.state.contas.ativas, "exigir_login": settings.exigir_login,
                "supabase_url": settings.supabase_url if app.state.contas.ativas else "",
                "supabase_anon_key": settings.supabase_anon_key if app.state.contas.ativas else ""}

    @app.post("/api/worker/registrar")
    async def registrar_worker(corpo: RegistroWorker, request: Request) -> dict:
        """O PC da equipe (scripts/worker_pc.py) avisa a cada minuto onde o modelo local está."""
        import secrets as _s
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not (settings.worker_token and token and _s.compare_digest(token, settings.worker_token)):
            raise HTTPException(403, "Token do worker inválido.")
        app.state.llm.registrar_worker(corpo.url)
        return {"ok": True, "ttl_s": 150}

    @app.get("/api/eu")
    async def api_eu(request: Request) -> dict:
        quem, dev = usuario(request)
        c = conta(request)
        return {"logado": bool(c), "conta": c and {k: c[k] for k in ("email", "nome", "foto")},
                "admin": dev, "cota": app.state.cota.situacao(quem, dev)}

    @app.post("/api/conta/criar")
    async def criar_conta(corpo: NovaConta, request: Request) -> dict:
        """Cria a conta pelo servidor, já confirmada: sem e-mail de confirmação e sem o limite de
        e-mails do Supabase. O navegador entra em seguida com e-mail e senha."""
        if not app.state.contas.ativas:
            raise HTTPException(503, "Contas desligadas neste servidor.")
        if not app.state.limitador_contas.permitir(cliente(request)):
            raise HTTPException(429, "Muitas contas criadas desta rede agora. Aguarde alguns minutos.")
        nome = " ".join(corpo.nome.split())
        if len(nome) < 2 or "@" in nome:
            raise HTTPException(400, "Digite seu nome de usuário (pelo menos 2 letras, sem e-mail).")
        criada, erro = await asyncio.to_thread(app.state.banco.criar_usuario, corpo.email.strip().lower(),
                                               corpo.senha, nome)
        if not criada:
            mensagens = {"existe": (409, 'Esse e-mail já tem conta. Use "Entrar".'),
                         "senha": (400, "Senha fraca: use pelo menos 8 caracteres, com letras e números."),
                         "falha": (502, "Não consegui criar a conta agora. Tente de novo em instantes.")}
            codigo, texto = mensagens[erro]
            raise HTTPException(codigo, texto)
        return {"criada": True}

    @app.post("/api/conta/nome")
    async def trocar_nome(corpo: NovoNome, request: Request) -> dict:
        c = conta(request)
        if not c:
            raise HTTPException(401, "Entre na sua conta para trocar o nome.")
        limitar_gravacao(request)
        nome = " ".join(corpo.nome.split())
        if len(nome) < 2 or "@" in nome:
            raise HTTPException(400, "Use um nome com pelo menos 2 letras, sem e-mail.")
        if not await asyncio.to_thread(app.state.banco.renomear_usuario, c["id"], nome):
            raise HTTPException(502, "Não consegui salvar o nome agora. Tente de novo.")
        app.state.contas.esquecer(c["id"])
        return {"nome": nome}

    @app.get("/entrar", include_in_schema=False)
    async def pagina_entrar() -> FileResponse:
        return FileResponse(WEB / "entrar.html", headers={"Cache-Control": "no-cache"})

    @app.get("/admin", include_in_schema=False)
    async def pagina_admin() -> FileResponse:
        # A página em si é pública; os dados (/api/admin/*) só saem para administradores.
        return FileResponse(WEB / "admin.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/admin/usuarios")
    async def admin_usuarios(request: Request) -> dict:
        exigir_admin(request)
        perfis = {}
        if app.state.banco:
            try:
                perfis = {"u:" + p["id"]: p for p in app.state.banco.selecionar(
                    "perfis", {"select": "id,email,nome,limite_tokens,criado_em", "order": "criado_em.desc"})}
            except Exception as exc:  # noqa: BLE001
                logger.warning("Perfis não lidos: %s", exc)
        uso = {r["quem"]: r for r in app.state.cota.relatorio()}
        contatos = app.state.contatos.todos()
        linhas = []
        for quem in list(perfis) + [q for q in uso if q not in perfis]:
            p, u = perfis.get(quem, {}), uso.get(quem, {})
            s = app.state.cota.situacao(quem)
            linhas.append({"quem": quem, "email": p.get("email"), "nome": p.get("nome"), "conta": quem.startswith("u:"),
                           "limite_proprio": p.get("limite_tokens"), "limite": s.get("limite"),
                           "usados_hoje": s.get("usados"), "plano": s["plano"], "criado_em": p.get("criado_em"),
                           "tokens_total": u.get("tokens", 0), "perguntas": u.get("perguntas", 0),
                           "ultimo": u.get("ultimo"), "feedback": contatos.get(quem)})
        return {"limite_padrao": settings.cota_tokens, "banco": bool(app.state.banco), "usuarios": linhas}

    @app.post("/api/admin/usuarios/{quem}/feedback")
    async def admin_feedback(quem: str, corpo: dict, request: Request) -> dict:
        """Caixinha "deu feedback": marcação compartilhada entre todos os administradores."""
        exigir_admin(request)
        c = conta(request)
        por = (c.get("email") if c else None) or "administrador"
        try:
            marca = await asyncio.to_thread(app.state.contatos.marcar, quem[:80], bool(corpo.get("feito")), por)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Marcação de feedback não salva: %s", exc)
            raise HTTPException(502, "Não salvou no banco. Confira se a tabela feedback_contatos existe "
                                     "(docs/supabase/schema.sql).") from exc
        return {"feedback": marca}

    @app.get("/api/admin/coleta")
    async def admin_coleta(request: Request, limite: int = 400) -> dict:
        """Tudo que os alunos deixaram (feedbacks, erros, perguntas e respostas, conversas) para o painel /admin."""
        exigir_admin(request)
        from . import painel
        return await asyncio.to_thread(painel.coletar, app.state.banco, app.state.registro,
                                       settings.dominios_ic, max(20, min(limite, 1000)))

    @app.post("/api/admin/usuarios/{quem}/limite")
    async def admin_limite(quem: str, corpo: LimiteConta, request: Request) -> dict:
        exigir_admin(request)
        app.state.cota.definir_limite(quem[:80], corpo.limite)
        return app.state.cota.situacao(quem[:80])

    @app.post("/api/admin/usuarios/{quem}/zerar")
    async def admin_zerar(quem: str, request: Request) -> dict:
        exigir_admin(request)
        app.state.cota.zerar(quem[:80])
        return app.state.cota.situacao(quem[:80])

    @app.post("/api/planos/ativar")
    async def ativar_plano(corpo: AtivarPlano, request: Request) -> dict:
        """Checkout SIMULADO: o cartão é validado no navegador e só os 4 últimos dígitos chegam aqui.
        Nada é cobrado; serve para testar o fluxo e liberar o modo completo sem o modo administrador."""
        limitar_gravacao(request)
        quem, dev = usuario(request)
        try:
            app.state.cota.ativar_plano(quem, corpo.plano, corpo.final_cartao)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return app.state.cota.situacao(quem, dev) | {"planos": PLANOS}

    @app.post("/api/planos/cancelar")
    async def cancelar_plano(request: Request) -> dict:
        limitar_gravacao(request)
        quem, dev = usuario(request)
        app.state.cota.cancelar_plano(quem)
        return app.state.cota.situacao(quem, dev) | {"planos": PLANOS}

    @app.get("/dev", include_in_schema=False)
    async def entrar_dev(chave: str = "") -> Response:
        """Abre uma vez /dev?chave=SUA_CHAVE: o navegador guarda o cookie e fica sem limite."""
        if not app.state.cota.eh_dev(chave):
            raise HTTPException(404, "Não encontrado.")
        r = Response(status_code=303, headers={"Location": "/"})
        r.set_cookie("tutoron_dev", chave, max_age=180 * 86400, httponly=True, samesite="lax")
        return r

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/status")
    async def status(request: Request) -> dict:
        local = await app.state.llm.local_status()
        dados = {
            "gemini": {"habilitado": settings.gemini_enabled, "modelos": list(settings.gemini_models)},
            "groq": {"habilitado": settings.groq_enabled, "modelos": list(settings.groq_models)},
            "cerebras": {"habilitado": settings.cerebras_enabled, "modelos": list(settings.cerebras_models)},
            "openrouter": {"habilitado": settings.openrouter_enabled, "modelos": list(settings.openrouter_models)},
            "local": local | {"pc_conectado": bool(app.state.llm.ollama_url)},
            "pausados": app.state.llm.breaker.state(),
            "livro_supabase": settings.supabase_enabled,
        }
        if requisicao_local(request):
            url = settings.data_dir / "url-publica.txt"
            dados["url_publica"] = url.read_text(encoding="utf-8-sig").strip() if url.exists() else None
        return dados

    def liberada(d: disciplinas.Disciplina) -> bool:
        lista = settings.disciplinas_em_validacao_liberadas
        return not d.em_validacao or d.id in lista or "todas" in lista

    def exigir_liberada(ident: str | None) -> None:
        """Barreira no servidor: o site esconde a opção, mas quem chama a API direto também é barrado."""
        d = disciplinas.obter(ident)
        if not liberada(d):
            raise HTTPException(403, MSG_EM_VALIDACAO.replace("{nome}", d.nome))

    def resolver_disciplina(ident, pergunta, contexto='', preferidas=(), geral=False):
        """`geral=True` (só no modo Tutor): sem disciplina identificada, o tutor orienta com
        conhecimento geral em vez de barrar o aluno (disciplinas sem acervo, como Controle)."""
        if ident == prompts.GERAL_ID:
            if geral:
                return ident
            ident = 'auto'
        if ident == 'auto':
            from .disciplina_auto import identificar
            ident = identificar(pergunta, contexto or '', preferidas)
            if ident is None and geral:
                return prompts.GERAL_ID
            if ident is None:
                raise HTTPException(409, 'Não consegui identificar a disciplina com segurança. '
                                    'Escolha a disciplina no seletor ou detalhe melhor o assunto.')
        exigir_liberada(ident)
        return disciplinas.obter(ident).id

    @app.get("/api/cursos")
    async def lista_cursos() -> JSONResponse:
        return JSONResponse(cursos.publico(), headers={"Cache-Control": "public, max-age=600"})

    @app.get("/api/disciplinas")
    async def lista_disciplinas() -> dict:
        return {"padrao": disciplinas.obter().id,
                "disciplinas": [d.publico() | {"disponivel": liberada(d)} for d in disciplinas.todas()]}

    # ------------------------------------------------------------------ modo Tutor e Validação (tarefas)
    @app.post("/api/perguntar")
    async def perguntar(corpo: Pergunta, request: Request) -> dict:
        limitar(request)
        exigir_cota(request)
        curso = corpo.curso if cursos.valido(corpo.curso, corpo.periodo) else None
        escolha = corpo.disciplina
        conversa_d = corpo.disciplina_conversa
        if escolha in (None, "auto") and conversa_d not in (None, "auto", prompts.GERAL_ID) and not corpo.foto:
            # Continuação da conversa: só troca de disciplina se a nova dúvida tiver sinal claro de outra.
            from .disciplina_auto import identificar
            escolha = identificar(corpo.pergunta) or conversa_d
        disciplina = resolver_disciplina(escolha, corpo.pergunta, '\n'.join(
            x for x in (corpo.contexto, corpo.foto, corpo.travou) if x), cursos.preferidas(curso, corpo.periodo),
            geral=True)
        cobrar_entrada(request, corpo.pergunta, corpo.contexto, corpo.foto, corpo.travou,
                       *[str(h.model_dump()) for h in corpo.historico], tipo="pergunta")
        t = app.state.tarefas.perguntar(corpo.pergunta, corpo.contexto, disciplina,
                                           ajuda=corpo.ajuda, leitura_foto=corpo.foto,
                                           historico=[h.model_dump() for h in corpo.historico],
                                           travou=corpo.travou,
                                           perfil=cursos.perfil(curso, corpo.periodo if curso else None, disciplina),
                                           modo=modo_de(request))
        t.dono = usuario(request)
        return t.publico()

    @app.get("/api/ajudas")
    async def ajudas() -> dict:
        return {"ajudas": [{"id": k, "nome": v[0]} for k, v in prompts.AJUDAS.items()],
                "animacao": animacao.disponivel()}

    @app.post("/api/foto")
    async def ler_foto(corpo: FotoPedido, request: Request) -> dict:
        limitar(request)
        exigir_cota(request)
        quem, dev = usuario(request)
        app.state.cota.cobrar(quem, 1500, dev, "foto")  # imagem + transcrição (estimativa fixa)
        # A foto precisa ser lida antes de inferir sua disciplina. A escolha auto
        # só roteia a pergunta depois que o aluno confere a transcrição.
        disciplina = None if corpo.disciplina in ('auto', prompts.GERAL_ID) else corpo.disciplina
        exigir_liberada(disciplina)
        try:
            imagem = foto.decodificar(corpo.imagem)
            return app.state.tarefas.ler_foto(imagem, disciplina, corpo.observacao).publico()
        except foto.FotoInvalida as exc:
            raise HTTPException(400, str(exc)) from None

    # ------------------------------------------------------------------ conversas salvas (contas)
    # Compactadas: só as últimas 40 trocas, pergunta até 800 e resposta até 2.500 caracteres
    # (~1 a 60 KB por conversa). O texto completo de cada resposta já fica em `perguntas`.
    def dono_conversa(request: Request) -> str:
        c = conta(request)
        if not c or not app.state.banco:
            raise HTTPException(401, "Entre na sua conta para salvar as conversas.")
        return "u:" + c["id"]

    @app.get("/api/conversas")
    async def listar_conversas(request: Request) -> dict:
        quem = dono_conversa(request)
        try:
            linhas = await asyncio.to_thread(app.state.banco.selecionar, "conversas", {
                "usuario": "eq." + quem, "select": "id,titulo,atualizado_em,n:dados->n",
                "order": "atualizado_em.desc", "limit": "60"})
        except Exception:  # noqa: BLE001 - tabela ainda não criada: o site segue sem histórico
            return {"conversas": [], "ativo": False}
        return {"conversas": linhas, "ativo": True}

    @app.get("/api/conversas/{ident}")
    async def abrir_conversa(ident: str, request: Request) -> dict:
        quem = dono_conversa(request)
        linhas = await asyncio.to_thread(app.state.banco.selecionar, "conversas", {
            "id": "eq." + ident[:40], "usuario": "eq." + quem, "select": "id,titulo,dados"})
        if not linhas:
            raise HTTPException(404, "Conversa não encontrada.")
        return linhas[0]

    @app.put("/api/conversas/{ident}")
    async def salvar_conversa(ident: str, corpo: ConversaSalva, request: Request) -> dict:
        quem = dono_conversa(request)
        limitar_gravacao(request)
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,40}", ident):
            raise HTTPException(400, "Identificador inválido.")
        trocas = [{"p": t.p[:800], "r": t.r[:2500], **({"a": t.a} if t.a else {})} for t in corpo.trocas[-40:]]
        # Upsert filtrado pelo dono: a chave inclui o usuário, então ninguém sobrescreve conversa alheia.
        app.state.banco.inserir("conversas", {"id": quem[2:10] + "-" + ident, "usuario": quem,
                                              "titulo": corpo.titulo[:120], "atualizado_em": agora(),
                                              "dados": {"n": len(trocas), "trocas": trocas}}, upsert="id")
        return {"salvo": True}

    @app.delete("/api/conversas/{ident}")
    async def apagar_conversa(ident: str, request: Request) -> dict:
        quem = dono_conversa(request)
        await asyncio.to_thread(app.state.banco.apagar, "conversas", {"id": "eq." + ident[:60], "usuario": "eq." + quem})
        return {"apagado": True}

    @app.post("/api/anexo")
    async def ler_anexo(corpo: AnexoPedido, request: Request) -> dict:
        """PDF: devolve o texto na hora; PDF escaneado (sem texto) vira leitura de imagem (tarefa)."""
        limitar(request)
        exigir_cota(request)
        try:
            dados = foto.decodificar_pdf(corpo.arquivo)
            texto, imagem = await asyncio.to_thread(foto.ler_pdf, dados)
        except foto.FotoInvalida as exc:
            raise HTTPException(400, str(exc)) from None
        if texto.strip():
            return {"status": "pronta", "texto": texto, "paginas_lidas": texto.count("[página ")}
        if not imagem:
            raise HTTPException(400, "Este PDF não tem texto nem imagem que eu consiga ler.")
        quem, dev = usuario(request)
        app.state.cota.cobrar(quem, 1500, dev, "foto")
        disciplina = None if corpo.disciplina in ("auto", prompts.GERAL_ID) else corpo.disciplina
        try:
            return app.state.tarefas.ler_foto(imagem, disciplina).publico()
        except foto.FotoInvalida as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/animar")
    async def animar(corpo: AnimarPedido, request: Request) -> dict:
        limitar(request)
        exigir_cota(request)
        quem, dev = usuario(request)
        app.state.cota.cobrar(quem, 3000, dev, "animacao")  # roteiro da animação (estimativa fixa)
        disciplina = resolver_disciplina(corpo.disciplina, corpo.pergunta, '\n'.join(
            x for x in (corpo.contexto, corpo.foto) if x), geral=True)
        if not animacao.disponivel():
            raise HTTPException(503, "As animações não estão instaladas neste servidor.")
        return app.state.tarefas.animar(corpo.pergunta, corpo.resposta, disciplina,
                                       contexto_aluno=corpo.contexto, leitura_foto=corpo.foto,
                                       formato_saida=corpo.formato).publico()

    @app.get('/api/visuais')
    async def exemplos_visuais() -> dict:
        from .animacao import galeria
        pasta = settings.data_dir / 'animacoes'
        return {'disponivel': animacao.disponivel(), 'exemplos': [galeria.resumo(e, pasta)
                for e in galeria.exemplos() if liberada(disciplinas.obter(e['disciplina']))]}

    @app.post('/api/visuais/{ident}')
    async def preparar_visual(ident: str, request: Request) -> dict:
        from .animacao import galeria
        limitar(request)
        try:
            exemplo = galeria.obter(ident)
        except KeyError:
            raise HTTPException(404, 'Exemplo não encontrado.') from None
        exigir_liberada(exemplo['disciplina'])
        if not animacao.disponivel():
            raise HTTPException(503, 'As animações não estão instaladas neste servidor.')
        return app.state.tarefas.animar_exemplo(ident).publico()

    @app.get("/api/animacoes/{ident}.mp4", include_in_schema=False)
    async def video(ident: str) -> FileResponse:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", ident):
            raise HTTPException(404, "Não encontrado.")
        caminho = settings.data_dir / "animacoes" / f"{ident}.mp4"
        if not caminho.is_file():
            raise HTTPException(404, "Esta animação expirou. Gere de novo.")
        return FileResponse(caminho, media_type="video/mp4", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/animacoes/{ident}.png", include_in_schema=False)
    async def imagem_gerada(ident: str) -> FileResponse:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,40}", ident):
            raise HTTPException(404, "Não encontrado.")
        caminho = settings.data_dir / "animacoes" / f"{ident}.png"
        if not caminho.is_file():
            raise HTTPException(404, "Esta imagem expirou. Gere de novo.")
        return FileResponse(caminho, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.get('/api/animacoes/{ident}.jpg', include_in_schema=False)
    async def poster_visual(ident: str) -> FileResponse:
        if not re.fullmatch(r'visual_[a-f0-9]{32}', ident):
            raise HTTPException(404, 'Não encontrado.')
        caminho = settings.data_dir / 'animacoes' / f'{ident}.jpg'
        if not caminho.is_file():
            raise HTTPException(404, 'Imagem não encontrada.')
        return FileResponse(caminho, media_type='image/jpeg', headers={'Cache-Control': 'private, max-age=3600'})

    @app.post("/api/comparar")
    async def comparar(corpo: Pergunta, request: Request) -> dict:
        limitar(request)
        exigir_cota(request)
        cobrar_entrada(request, corpo.pergunta, corpo.contexto, tipo="comparacao")
        disciplina = resolver_disciplina(corpo.disciplina, corpo.pergunta, corpo.contexto)
        return app.state.tarefas.comparar(corpo.pergunta, corpo.contexto, disciplina).publico()

    @app.get("/api/tarefas/{ident}")
    async def tarefa(ident: str) -> JSONResponse:
        t = app.state.tarefas.obter(ident[:40])
        if not t:
            raise HTTPException(404, "Esta resposta expirou ou o servidor foi reiniciado. Envie a pergunta de novo.")
        dono = getattr(t, "dono", None)
        if dono and t.concluida is not None and not getattr(t, "cobrada", False):
            t.cobrada = True  # cobra a resposta uma vez só, quando fica pronta
            app.state.cota.cobrar(dono[0], estimar_tokens(t.texto, str(t.resultado)), dono[1], "resposta")
        return JSONResponse(t.publico(), headers={"Cache-Control": "no-store"})

    @app.post("/api/feedback")
    async def feedback(corpo: Feedback, request: Request) -> dict:
        limitar_gravacao(request)
        app.state.registro.anexar("feedback.jsonl", {"data": agora(), **corpo.model_dump()})
        return {"salvo": True}

    @app.post("/api/avaliar")
    async def avaliar(corpo: Avaliacao, request: Request) -> dict:
        limitar_gravacao(request)
        comparacao = app.state.registro.concluir_comparacao(corpo.sessao)
        if not comparacao:
            if app.state.registro.ja_avaliada(corpo.sessao):
                return {"salvo": True}  # reenvio após queda de rede: a avaliação já está gravada
            raise HTTPException(400, "Esta comparação expirou. Gere uma nova.")
        lados = comparacao["lados"]
        notas = {lados["A"]: corpo.A.model_dump(), lados["B"]: corpo.B.model_dump()}
        app.state.registro.anexar("validacao/avaliacoes.jsonl", {
            "sessao": corpo.sessao, "data": agora(), "data_comparacao": comparacao["data"],
            "disciplina": comparacao.get("disciplina", disciplinas.obter().id),
            "pergunta": comparacao["pergunta"], "contexto": comparacao.get("contexto"),
            "preferida": corpo.preferida,
            "preferida_condicao": "empate" if corpo.preferida == "empate" else lados[corpo.preferida],
            "lado_tutoron": "A" if lados["A"] == "tutoron" else "B",
            "notas": notas, "notas_por_lado": {"A": corpo.A.model_dump(), "B": corpo.B.model_dump()},
            "comentario": corpo.comentario, "curso": corpo.curso, "periodo": corpo.periodo,
            "respostas": comparacao["respostas"]})
        return {"salvo": True}

    # ------------------------------------------------------------------ resultados (só local)
    @app.get("/api/resultados")
    async def api_resultados(request: Request) -> dict:
        if not requisicao_local(request):
            raise HTTPException(404, "Não encontrado.")
        return resumo(app.state.registro)

    @app.post("/api/reiniciar-modelos")
    async def reiniciar_modelos(request: Request) -> dict:
        if not requisicao_local(request):
            raise HTTPException(404, "Não encontrado.")
        app.state.llm.breaker = type(app.state.llm.breaker)()
        await app.state.llm.warm_up()
        return {"ok": True, "local": await app.state.llm.local_status(), "tarefas_ativas": app.state.tarefas.ativas()}

    @app.get("/api/uso")
    async def api_uso(request: Request) -> dict:
        if not requisicao_local(request):
            raise HTTPException(404, "Não encontrado.")
        return {"limite": settings.cota_tokens, "janela_h": settings.cota_janela_h,
                "alunos": app.state.cota.relatorio()}

    @app.get("/uso", include_in_schema=False)
    async def pagina_uso(request: Request) -> FileResponse:
        if not requisicao_local(request):
            raise HTTPException(404, "Não encontrado.")
        return FileResponse(WEB / "uso.html", headers={"Cache-Control": "no-cache"})

    @app.get("/resultados", include_in_schema=False)
    async def pagina_resultados(request: Request) -> FileResponse:
        if not requisicao_local(request):
            raise HTTPException(404, "Não encontrado.")
        return FileResponse(WEB / "resultados.html", headers={"Cache-Control": "no-cache"})

    # ------------------------------------------------------------------ compatibilidade (CLI)
    @app.post("/api/v1/questions", response_model=QuestionResponse)
    async def ask_question(payload: QuestionRequest, request: Request) -> QuestionResponse:
        limitar(request)
        exigir_cota(request)
        disciplina = resolver_disciplina(payload.subject, payload.question, payload.context)
        t = app.state.tarefas.perguntar(payload.question, payload.context, disciplina)
        while t.concluida is None:
            await asyncio.sleep(0.5)
        if t.status != "pronta":
            raise HTTPException(503, MSG_INDISPONIVEL)
        return QuestionResponse(answer=t.texto, source="tutoron-rag", metadata={
            "model": t.rotulo, "latency_ms": round(t.resultado.get("segundos", 0) * 1000),
            "chunks_used": len(t.fontes), "sources": t.fontes, "subject": disciplina})

    return app


app = create_app()
