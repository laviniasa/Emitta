"""API web (FastAPI).

Rode com:  uvicorn app.api:app --reload
Documentação interativa:  http://localhost:8000/docs

Páginas:
  /                              apresentação
  /entrar                        login, primeiro acesso, troca de senha
  /escritorio                    painel do contador
  /empresa                       app da empresa

Rotas da API:
  /status                        situação do servidor (público)
  /auth/...                      login, sessão, senha, verificação em duas etapas
  /catalogo/servicos             lista nacional (contador)
  /contador/...                  painel do contador (só contador)
  /app/{cliente_id}/...          app da empresa (a empresa só acessa a própria)

Segurança:
  - sessão em cookie HttpOnly + Secure + SameSite=Strict (o JavaScript não lê);
  - toda requisição que altera dados exige o cabeçalho X-Emitta (proteção CSRF);
  - limite de tentativas de login por IP, além do bloqueio por conta;
  - cabeçalhos de segurança (CSP, HSTS, anti-iframe).
"""

import base64
from contextlib import asynccontextmanager
import json
import binascii
import os
import re
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response as RespostaBruta
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import regras
from .autenticacao import (
    AcessoNegado,
    ContaDesativada,
    ContaPendente,
    ErroAutenticacao,
    MSG_BLOQUEADO,
    DURACAO_SESSAO,
    ServicoAutenticacao,
)
from . import assistente
from . import recorrentes
from . import importar_xml
from .assinatura import ErroCertificado
from .catalogo import carregar_catalogo, ibscbs_sugerido, opcoes_ibscbs, servicos_por_cnae
from .certificados import ProvedorCertificados, preparar_certificado
from .config import carregar_config
from .consulta_cnpj import CnpjNaoEncontrado, ConsultaCnpj, ConsultaIndisponivel
from .emissao import (
    ClienteNaoEncontrado,
    NotaEmProcessamento,
    NotaNaoEncontrada,
    RejeitadaPelaPrefeitura,
    ServicoEmissao,
    xml_para_download,
)
from .pdf_nota import gerar_pdf
from .repositorio import Nota, Repositorio, Usuario
from .seguranca import LimitadorTentativas
from .sefin import SefinNacional, SefinSimulada

PASTA_WEB = Path(__file__).parent / "web"
COOKIE = "emitta_sessao"
CABECALHO_CSRF = "x-emitta"
METODOS_QUE_ALTERAM = {"POST", "PUT", "PATCH", "DELETE"}
# Rotas liberadas mesmo quando a pessoa ainda precisa trocar a senha provisória.
LIBERADAS_SEM_TROCA = {"/auth/eu", "/auth/senha", "/auth/sair"}

CSP = "; ".join([
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src https://fonts.gstatic.com",
    "img-src 'self' data:",
    "connect-src 'self'",
    "frame-ancestors 'none'",
    "base-uri 'self'",
    "form-action 'self'",
])


# ---------------------------------------------------------------- modelos

class NovoCliente(BaseModel):
    cnpj: str
    razao_social: str
    municipio_ibge: str = Field(min_length=7, max_length=7, description="Código IBGE do município")
    municipio_nome: str
    aliquota_iss: Decimal = Field(ge=2, le=5, description="ISS: entre 2% e 5% (lei)")
    opcao_simples: Literal["1", "2", "3"] = Field("3", description="1 não optante, 2 MEI, 3 ME/EPP")
    prazo_cancelamento_dias: int | None = Field(None, ge=0, le=3650)
    p_tot_trib_sn: Decimal | None = Field(None, ge=0, le=100, description="% aproximado de tributos do Simples (ME/EPP)")
    reg_ap_trib_sn: Literal["1", "2", "3"] = "1"
    abertura: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="Data de abertura do CNPJ (Receita)")


class ServicoLiberado(BaseModel):
    codigo: str
    apelido: str | None = None
    codigo_municipal: str | None = None  # complemento da prefeitura (cTribMun), 3 dígitos
    # Reforma Tributária (IBS/CBS). Vazios: o EmitHub usa a sugestão do Anexo VIII.
    nbs: str | None = Field(None, pattern=r"^\d{9}$")
    cind_op: str | None = Field(None, pattern=r"^\d{6}$")
    cclass_trib: str | None = Field(None, pattern=r"^\d{6}$")


class ListaServicos(BaseModel):
    servicos: list[ServicoLiberado]


class NovaNota(BaseModel):
    codigo_servico: str
    tomador_documento: str
    tomador_nome: str
    valor: str = Field(examples=["1500,00"])
    descricao: str | None = Field(None, max_length=2000)
    competencia: str | None = Field(None, description="Data do serviço (AAAA-MM-DD). Padrão: hoje.")
    iss_retido: bool = False
    chave_envio: str | None = Field(None, max_length=64, description="Identificador único deste envio (evita nota duplicada)")
    informacoes_complementares: str | None = Field(None, max_length=2000)


class ArquivoXml(BaseModel):
    nome: str = Field(max_length=200)
    conteudo_base64: str = Field(max_length=1_400_000)


class ArquivosXml(BaseModel):
    arquivos: list[ArquivoXml] = Field(min_length=1, max_length=30)


class NotaImportada(BaseModel):
    chave: str = Field(min_length=3, max_length=80)
    numero: str | None = Field(None, max_length=30)
    data: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    valor_centavos: int = Field(ge=0, le=10_000_000_000)
    tomador_documento: str | None = Field(None, pattern=r"^(\d{11}|\d{14})?$")
    tomador_nome: str | None = Field(None, max_length=150)
    codigo_servico: str | None = Field(None, pattern=r"^\d{6}$")
    descricao: str | None = Field(None, max_length=300)


class NotasImportadas(BaseModel):
    notas: list[NotaImportada] = Field(min_length=1, max_length=3000)


class NovaRecorrencia(BaseModel):
    codigo_servico: str
    tomador_documento: str
    tomador_nome: str = Field(min_length=1, max_length=150)
    valor: str = Field(examples=["1500,00"])
    descricao: str | None = Field(None, max_length=2000)
    informacoes_complementares: str | None = Field(None, max_length=2000)
    iss_retido: bool = False
    dia: int = Field(ge=1, le=28, description="Dia do mês em que a nota sai (1 a 28)")


class MudancaRecorrencia(BaseModel):
    ativa: bool | None = None
    dia: int | None = Field(None, ge=1, le=28)
    valor: str | None = None
    descricao: str | None = Field(None, max_length=2000)


class ContatoEscritorio(BaseModel):
    nome: str | None = Field(None, max_length=120)
    telefone: str | None = Field(None, max_length=30, pattern=r"^[0-9()+\-. ]*$")
    email: str | None = Field(None, max_length=120, pattern=r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$")


class MensagemAssistente(BaseModel):
    de: Literal["pessoa", "assistente"]
    texto: str = Field(max_length=4000)


class ConversaAssistente(BaseModel):
    mensagens: list[MensagemAssistente] = Field(max_length=40)
    cliente_id: int | None = None


class NotaExterna(BaseModel):
    chave: str | None = Field(default=None, max_length=80, description="Chave de acesso (50 números)")
    xml: str | None = Field(default=None, max_length=1_000_000, description="XML da NFS-e autorizada")


class PedidoCancelamento(BaseModel):
    motivo: str = Field(description="erro | nao_prestado | outro")
    texto: str | None = None


class Instalacao(BaseModel):
    codigo: str
    nome: str
    email: str
    senha: str


VERSAO_TERMOS = "22/11/2026"


class Cadastro(BaseModel):
    nome: str = Field(max_length=120)
    email: str = Field(max_length=254)
    senha: str = Field(max_length=200)
    tipo: Literal["contador", "autonomo"] = "contador"  # autonomo = MEI/autônomo sem contador
    aceite_termos: bool = False  # caixinha "Li e aceito os Termos de uso e a Política de privacidade"


class Login(BaseModel):
    email: str
    senha: str


class Codigo2FA(BaseModel):
    desafio: str
    codigo: str


class TrocaSenha(BaseModel):
    atual: str
    nova: str


class AtivarCodigo(BaseModel):
    codigo: str


class ConfirmarSenha(BaseModel):
    senha: str


class NovoAcesso(BaseModel):
    nome: str
    email: str


TIPOS_DOCUMENTO = {
    "darf": "DARF", "das": "DAS", "iss": "Guia do ISS", "inss": "INSS / GPS", "fgts": "FGTS",
    "outro": "Documento",
}
LIMITE_DOCUMENTO = 5 * 1024 * 1024  # 5 MB por arquivo


class NovoDocumento(BaseModel):
    tipo: Literal["darf", "das", "iss", "inss", "fgts", "outro"]
    titulo: str | None = Field(default=None, max_length=80)
    competencia: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}$")
    valor: str | None = Field(default=None, max_length=20)
    vencimento: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    arquivo_nome: str = Field(max_length=120)
    arquivo_base64: str = Field(max_length=LIMITE_DOCUMENTO * 4 // 3 + 8)


class MarcarPago(BaseModel):
    pago: bool


class EnvioCertificado(BaseModel):
    arquivo_base64: str = Field(max_length=100_000)
    senha: str = Field(max_length=200)


def usuario_json(u: Usuario) -> dict:
    return {
        "id": u.id, "nome": u.nome, "email": u.email, "papel": u.papel,
        "cliente_id": u.cliente_id, "trocar_senha": bool(u.trocar_senha), "dois_fatores": bool(u.totp_ativo),
    }


def ip_do_pedido(request: Request) -> str:
    # No Render, o proxy acrescenta o IP real no FIM do X-Forwarded-For.
    # Pegamos o último para que um valor forjado pelo navegador não conte.
    encaminhado = request.headers.get("x-forwarded-for")
    if encaminhado:
        return encaminhado.split(",")[-1].strip()
    return request.client.host if request.client else "desconhecido"


def criar_app(
    servico: ServicoEmissao | None = None,
    auth: ServicoAutenticacao | None = None,
    cookie_seguro: bool | None = None,
    consulta_cnpj: ConsultaCnpj | None = None,
    agendador: bool = False,
) -> FastAPI:
    if servico is None:
        config = carregar_config()
        sefin = SefinSimulada() if config.ambiente == "simulacao" else SefinNacional(config.url_sefin, config.url_adn)
        servico = ServicoEmissao(
            repo=Repositorio(config.banco),
            sefin=sefin,
            config=config,
            certificados=ProvedorCertificados(permitir_teste=config.ambiente == "simulacao"),
        )
    repo = servico.repo
    auth = auth or ServicoAutenticacao(repo)
    if cookie_seguro is None:
        cookie_seguro = os.getenv("EMITTA_COOKIE_SEGURO", "1") != "0"
    if not cookie_seguro and servico.config.ambiente != "simulacao":
        raise RuntimeError("EMITTA_COOKIE_SEGURO=0 só é permitido no modo simulação.")
    limitador = LimitadorTentativas(limite=10, janela=15 * 60)
    limitador_consultas = LimitadorTentativas(limite=30, janela=60)
    limitador_cadastros = LimitadorTentativas(limite=5, janela=60 * 60)
    consulta_cnpj = consulta_cnpj or ConsultaCnpj()

    # A documentação técnica da API (/docs, /redoc, /openapi.json) só existe no modo simulação.
    docs = servico.config.ambiente == "simulacao"
    @asynccontextmanager
    async def ciclo_de_vida(app_: FastAPI):
        ligar = getattr(app_.state, "ligar_agendador", None)
        agendador_ = ligar() if ligar else None
        yield
        if agendador_ is not None:
            agendador_.parar.set()

    app = FastAPI(title="EmitHub", version="0.2.0", docs_url="/docs" if docs else None,
                  redoc_url="/redoc" if docs else None, openapi_url="/openapi.json" if docs else None,
                  lifespan=ciclo_de_vida)

    # ------------------------------------------------------------ proteções gerais

    @app.middleware("http")
    async def protecoes(request: Request, call_next):
        caminho = request.url.path
        if request.method in METODOS_QUE_ALTERAM and request.headers.get(CABECALHO_CSRF) != "1":
            # Sem o cabeçalho: ou é um envio forjado por outro site, ou uma aba
            # antiga do EmitHub (de antes do login) ainda aberta no aparelho.
            return JSONResponse({"detail": {
                "codigo": "pagina_desatualizada",
                "mensagem": "Esta página do EmitHub está desatualizada. Feche esta aba e abra "
                            f"{request.url.netloc}/entrar numa aba nova.",
            }}, 403)
        resposta = await call_next(request)
        resposta.headers["X-Content-Type-Options"] = "nosniff"
        resposta.headers["Referrer-Policy"] = "same-origin"
        resposta.headers["X-Frame-Options"] = "DENY"
        resposta.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if not caminho.startswith(("/docs", "/redoc", "/openapi.json")):
            resposta.headers["Content-Security-Policy"] = CSP
        if cookie_seguro:
            resposta.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if caminho.startswith(("/auth", "/contador", "/app/", "/catalogo", "/admin", "/consulta")):
            resposta.headers["Cache-Control"] = "no-store"
        elif caminho.startswith("/static/"):
            # Sempre confere se há versão nova (evita o celular usar arquivo velho).
            resposta.headers["Cache-Control"] = "no-cache"
        return resposta

    def gravar_sessao(resposta: Response, token: str) -> None:
        resposta.set_cookie(
            COOKIE, token, max_age=int(DURACAO_SESSAO.total_seconds()), httponly=True,
            secure=cookie_seguro, samesite="strict", path="/",
        )

    def limitar(request: Request) -> None:
        if not limitador.permitir(ip_do_pedido(request)):
            raise HTTPException(429, MSG_BLOQUEADO)

    def evento(tipo: str, request: Request | None = None, usuario: Usuario | None = None,
               email: str | None = None, detalhe: str | None = None) -> None:
        """Registro de atividades (aparece na tela de administração)."""
        repo.registrar_evento(
            quando=datetime.now(timezone.utc).isoformat(timespec="seconds"), tipo=tipo,
            usuario_id=usuario.id if usuario else None,
            email=(usuario.email if usuario else email),
            papel=usuario.papel if usuario else None,
            detalhe=(detalhe or "")[:300] or None,
            ip=ip_do_pedido(request) if request else None,
        )

    def usuario_atual(request: Request) -> Usuario:
        usuario = auth.usuario_da_sessao(request.cookies.get(COOKIE))
        if usuario is None:
            raise HTTPException(401, "Sua sessão terminou. Entre de novo.")
        if usuario.trocar_senha and request.url.path not in LIBERADAS_SEM_TROCA:
            raise HTTPException(403, {"mensagem": "Troque a senha provisória para continuar.", "codigo": "trocar_senha"})
        return usuario

    def contador_atual(usuario: Usuario = Depends(usuario_atual)) -> Usuario:
        # MEI/autônomo sem contador usa a mesma área para configurar a própria empresa.
        if usuario.papel not in ("contador", "autonomo"):
            raise HTTPException(403, "Área exclusiva do contador.")
        return usuario

    # Só para a fase de testes: EMITTA_ADMIN_2FA_OPCIONAL=1 deixa entrar na administração sem
    # a verificação em duas etapas. Nunca vale no ambiente de produção do governo.
    admin_2fa_opcional = (os.getenv("EMITTA_ADMIN_2FA_OPCIONAL", "").strip().lower() in ("1", "sim", "true")
                          and servico.config.ambiente != "producao")

    def admin_atual(usuario: Usuario = Depends(usuario_atual)) -> Usuario:
        if usuario.papel != "admin":
            raise HTTPException(404, "Não encontrado.")
        if not usuario.totp_ativo and not admin_2fa_opcional:
            raise HTTPException(403, {"mensagem": "Ative a verificação em duas etapas para usar a administração.",
                                      "codigo": "admin_2fa"})
        return usuario

    def dono_do_cliente(cliente_id: int, usuario: Usuario = Depends(contador_atual)) -> Usuario:
        # Separação por login: o contador só acessa as empresas que ele cadastrou.
        # 404 (e não 403) para não confirmar que empresas de outros existem.
        cliente = repo.buscar_cliente(cliente_id)
        if not cliente or cliente.contador_id != usuario.id:
            raise HTTPException(404, "Empresa não encontrada.")
        return usuario

    def autorizar_empresa(cliente_id: int, usuario: Usuario = Depends(usuario_atual)) -> Usuario:
        # A empresa só enxerga a si mesma; o contador, só as empresas dele;
        # a administração não acessa dados fiscais.
        if usuario.papel == "empresa" and usuario.cliente_id == cliente_id:
            return usuario
        if usuario.papel in ("contador", "autonomo"):
            cliente = repo.buscar_cliente(cliente_id)
            if cliente and cliente.contador_id == usuario.id:
                return usuario
        raise HTTPException(404, "Empresa não encontrada.")

    def erro_auth(e: Exception) -> HTTPException:
        if isinstance(e, AcessoNegado):
            return HTTPException(403, str(e))
        return HTTPException(400, str(e))

    # ------------------------------------------------------------ páginas

    app.mount("/static", StaticFiles(directory=PASTA_WEB), name="static")

    def pagina(nome: str, request: Request | None = None):
        # no-store: o navegador nunca guarda a página, então sempre pega a versão atual.
        if request is not None:
            # Prévia do link (WhatsApp, LinkedIn...): a imagem e o endereço saem do mesmo
            # domínio que a pessoa compartilhou (emithub.onrender.com, emitthub.com.br...).
            html = (PASTA_WEB / nome).read_text(encoding="utf-8").replace("__ORIGEM__", f"https://{request.url.netloc}")
            return HTMLResponse(html, headers={"Cache-Control": "no-store"})
        return FileResponse(PASTA_WEB / nome, headers={"Cache-Control": "no-store"})

    # Endereço que não existe, aberto no navegador: página com a cara do EmitHub (status 404).
    # Chamadas da API (fetch, JSON) continuam recebendo o erro em JSON.
    from starlette.exceptions import HTTPException as ErroHttp

    @app.exception_handler(ErroHttp)
    async def nao_encontrado(request: Request, erro: ErroHttp):
        aceita = request.headers.get("accept", "")
        if (erro.status_code == 404 and request.method == "GET" and "text/html" in aceita
                and request.headers.get("x-emitta") is None):
            return FileResponse(PASTA_WEB / "nao-encontrado.html", status_code=404, headers={"Cache-Control": "no-store"})
        return JSONResponse({"detail": erro.detail}, status_code=erro.status_code, headers=getattr(erro, "headers", None))

    @app.get("/", include_in_schema=False)
    def pagina_inicial(request: Request):
        return pagina("index.html", request)

    def veio_de_fora(request: Request) -> bool:
        # Link aberto de fora (WhatsApp, Instagram, digitado): sem endereço de volta
        # e sem ter vindo de outra página do próprio EmitHub.
        if request.url.query:
            return False
        origem = request.headers.get("referer") or ""
        return not origem.startswith(f"{request.url.scheme}://{request.url.netloc}/") and \
            not origem.startswith(f"https://{request.url.netloc}/")

    @app.get("/entrar", include_in_schema=False)
    def pagina_entrar(request: Request):
        # Quem chega por um link de fora vê primeiro a página que explica o EmitHub.
        if veio_de_fora(request):
            return RedirectResponse("/", 307, headers={"Cache-Control": "no-store"})
        resposta = pagina("entrar.html", request)
        # Manda o navegador apagar cópias antigas do site guardadas no aparelho
        # (versões de antes do login ficavam presas no cache de alguns celulares).
        resposta.headers["Clear-Site-Data"] = '"cache"'
        return resposta

    @app.get("/escritorio", include_in_schema=False)
    def pagina_painel():
        return pagina("painel.html")

    @app.get("/empresa", include_in_schema=False)
    def pagina_app():
        return pagina("app.html")

    # ---------------------------------------------------------- app instalável (PWA)
    @app.get("/abrir", include_in_schema=False)
    def pagina_abrir(request: Request):
        # O ícone do app abre /abrir?origem=app; um link /abrir solto vai para a página inicial.
        if veio_de_fora(request):
            return RedirectResponse("/", 307, headers={"Cache-Control": "no-store"})
        # Abertura com a animação da nota; decide para onde levar cada pessoa.
        return FileResponse(PASTA_WEB / "abrir.html", headers={"Cache-Control": "no-cache"})

    @app.get("/ajuda", include_in_schema=False)
    def pagina_ajuda(request: Request):
        return pagina("ajuda.html", request)

    @app.get("/termos", include_in_schema=False)
    def pagina_termos():
        return pagina("termos.html")

    @app.get("/privacidade", include_in_schema=False)
    def pagina_privacidade():
        return pagina("privacidade.html")

    @app.get("/suporte", tags=["status"])
    def suporte():
        """Canais de atendimento, definidos no servidor (EMITTA_SUPORTE_WHATSAPP e EMITTA_SUPORTE_EMAIL)."""
        whatsapp = "".join(ch for ch in os.getenv("EMITTA_SUPORTE_WHATSAPP", "") if ch.isdigit())
        if whatsapp and not whatsapp.startswith("55"):
            whatsapp = "55" + whatsapp
        email = os.getenv("EMITTA_SUPORTE_EMAIL", "").strip()
        return {
            "whatsapp": whatsapp if 12 <= len(whatsapp) <= 13 else None,
            "email": email if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) else None,
        }

    @app.get("/offline", include_in_schema=False)
    def pagina_offline():
        return FileResponse(PASTA_WEB / "offline.html", headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifesto():
        return FileResponse(PASTA_WEB / "manifest.webmanifest", media_type="application/manifest+json",
                            headers={"Cache-Control": "no-cache"})

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        # Servido na raiz para valer para o site todo; sempre conferido (no-cache).
        return FileResponse(PASTA_WEB / "sw.js", media_type="text/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    @app.get("/admin", include_in_schema=False)
    def pagina_admin():
        resposta = pagina("admin.html")
        resposta.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resposta

    # Endereços antigos: redirecionam para os novos (celulares guardavam cópias velhas).
    @app.get("/painel", include_in_schema=False)
    def antigo_painel():
        return RedirectResponse("/escritorio", 307, headers={"Cache-Control": "no-store"})

    @app.get("/app", include_in_schema=False)
    def antigo_app(request: Request):
        destino = "/empresa" + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(destino, 307, headers={"Cache-Control": "no-store"})

    @app.get("/status", tags=["status"])
    def status():
        return {"app": "EmitHub", "ambiente": servico.config.ambiente}

    # ------------------------------------------------------------ autenticação

    @app.get("/auth/situacao", tags=["autenticação"])
    def situacao():
        return {
            "precisa_instalar": auth.precisa_instalar(),
            "instalacao_disponivel": bool(auth.codigo_instalacao),
        }

    @app.post("/auth/instalacao", tags=["autenticação"])
    def instalar(dados: Instalacao, request: Request, response: Response):
        """Cria a conta de administração (uma vez só, com o código de instalação)."""
        limitar(request)
        try:
            usuario = auth.instalar(dados.codigo, dados.nome, dados.email, dados.senha)
            resultado = auth.entrar(usuario.email, dados.senha)
        except (ErroAutenticacao, AcessoNegado) as e:
            evento("instalacao_recusada", request, email=dados.email, detalhe=str(e))
            raise erro_auth(e)
        evento("administracao_criada", request, usuario)
        gravar_sessao(response, resultado.token_sessao)
        return {"usuario": usuario_json(usuario)}

    @app.post("/auth/cadastro", tags=["autenticação"])
    def cadastrar_contador(dados: Cadastro, request: Request, response: Response):
        """Contador cria a própria conta. Ele só enxerga as empresas que cadastrar."""
        limitar(request)
        if not limitador_cadastros.permitir(ip_do_pedido(request)):
            raise HTTPException(429, "Muitas contas criadas deste aparelho. Tente mais tarde.")
        if not dados.aceite_termos:
            raise HTTPException(400, "Para criar a conta, aceite os Termos de uso e a Política de privacidade.")
        try:
            usuario = auth.cadastrar_contador(dados.nome, dados.email, dados.senha, papel=dados.tipo)
        except ErroAutenticacao as e:
            raise erro_auth(e)
        # Não abre sessão: a conta só funciona depois da aprovação.
        evento("autonomo_pediu_acesso" if dados.tipo == "autonomo" else "contador_pediu_acesso", request, usuario,
               detalhe=f"Aceitou os Termos de uso e a Política de privacidade de {VERSAO_TERMOS}")
        return {"pendente": True, "email": usuario.email}

    @app.post("/auth/entrar", tags=["autenticação"])
    def entrar(dados: Login, request: Request, response: Response):
        limitar(request)
        try:
            resultado = auth.entrar(dados.email, dados.senha)
        except ErroAutenticacao as e:
            tipo = ("conta_desativada_tentou_entrar" if isinstance(e, ContaDesativada)
                    else "conta_pendente_tentou_entrar" if isinstance(e, ContaPendente)
                    else "bloqueio_por_tentativas" if str(e) == MSG_BLOQUEADO else "senha_errada")
            evento(tipo, request, email=(dados.email or "")[:254])
            raise HTTPException(401, str(e))
        if resultado.desafio_2fa:
            return {"precisa_2fa": True, "desafio": resultado.desafio_2fa}
        evento("entrou", request, resultado.usuario)
        gravar_sessao(response, resultado.token_sessao)
        return {"usuario": usuario_json(resultado.usuario)}

    @app.post("/auth/2fa", tags=["autenticação"])
    def confirmar_2fa(dados: Codigo2FA, request: Request, response: Response):
        limitar(request)
        try:
            resultado = auth.confirmar_2fa(dados.desafio, dados.codigo)
        except ErroAutenticacao as e:
            evento("codigo_2fa_errado", request, detalhe=str(e))
            raise HTTPException(401, str(e))
        evento("entrou", request, resultado.usuario, detalhe="com verificação em duas etapas")
        gravar_sessao(response, resultado.token_sessao)
        return {"usuario": usuario_json(resultado.usuario)}

    @app.post("/auth/sair", tags=["autenticação"])
    def sair(request: Request, response: Response):
        token = request.cookies.get(COOKIE)
        usuario = auth.usuario_da_sessao(token)
        auth.sair(token)
        if usuario:
            evento("saiu", request, usuario)
        response.delete_cookie(COOKIE, path="/", secure=cookie_seguro, httponly=True, samesite="strict")
        return {"ok": True}

    @app.get("/auth/eu", tags=["autenticação"])
    def eu(usuario: Usuario = Depends(usuario_atual)):
        return usuario_json(usuario)

    @app.post("/auth/senha", tags=["autenticação"])
    def trocar_senha(dados: TrocaSenha, request: Request, usuario: Usuario = Depends(usuario_atual)):
        limitar(request)
        try:
            atualizado = auth.trocar_senha(usuario, dados.atual, dados.nova, request.cookies.get(COOKIE))
        except ErroAutenticacao as e:
            raise erro_auth(e)
        evento("senha_trocada", request, usuario)
        return usuario_json(atualizado)

    @app.post("/auth/2fa/iniciar", tags=["autenticação"])
    def iniciar_2fa(usuario: Usuario = Depends(usuario_atual)):
        try:
            segredo, uri = auth.iniciar_2fa(usuario)
        except ErroAutenticacao as e:
            raise erro_auth(e)
        # Mostrado uma única vez, para a pessoa cadastrar no aplicativo autenticador.
        return {"segredo": segredo, "uri": uri}

    @app.post("/auth/2fa/ativar", tags=["autenticação"])
    def ativar_2fa(dados: AtivarCodigo, request: Request, usuario: Usuario = Depends(usuario_atual)):
        limitar(request)
        try:
            atualizado = auth.ativar_2fa(usuario, dados.codigo)
        except ErroAutenticacao as e:
            raise erro_auth(e)
        evento("duas_etapas_ativada", request, usuario)
        return usuario_json(atualizado)

    @app.post("/auth/2fa/desativar", tags=["autenticação"])
    def desativar_2fa(dados: ConfirmarSenha, request: Request, usuario: Usuario = Depends(usuario_atual)):
        limitar(request)
        if usuario.papel == "admin":
            raise HTTPException(403, "Na administração, a verificação em duas etapas é obrigatória.")
        try:
            atualizado = auth.desativar_2fa(usuario, dados.senha)
        except ErroAutenticacao as e:
            raise erro_auth(e)
        evento("duas_etapas_desativada", request, usuario)
        return usuario_json(atualizado)

    # ------------------------------------------------------------ administração

    PAPEIS = {"admin": "Administração", "contador": "Contador", "empresa": "Empresa", "autonomo": "MEI/autônomo"}

    @app.get("/admin/contas", tags=["administração"])
    def admin_contas(_: Usuario = Depends(admin_atual)):
        """Contas e situação de acesso. Não inclui notas nem certificados."""
        empresas = repo.contar_empresas_por_contador()
        agora = datetime.now(timezone.utc)
        contas = []
        for u in repo.listar_usuarios():
            bloqueada = bool(u["bloqueado_ate"] and datetime.fromisoformat(u["bloqueado_ate"]) > agora)
            contas.append({
                "id": u["id"], "nome": u["nome"], "email": u["email"], "papel": u["papel"],
                "papel_nome": PAPEIS.get(u["papel"], u["papel"]),
                "ativo": bool(u["ativo"]), "bloqueada": bloqueada, "dois_fatores": bool(u["totp_ativo"]),
                "aguardando_primeiro_acesso": bool(u["trocar_senha"]),
                "aguardando_aprovacao": not u["aprovado"],
                "ultimo_acesso": u["ultimo_acesso"], "criado_em": u["criado_em"],
                "empresa": u["empresa"], "contador": u["contador"],
                "empresas_cadastradas": empresas.get(u["id"], 0) if u["papel"] == "contador" else None,
            })
        return contas

    @app.get("/admin/atividades", tags=["administração"])
    def admin_atividades(usuario_id: int | None = None, limite: int = 200, _: Usuario = Depends(admin_atual)):
        return repo.listar_eventos(limite=max(1, min(limite, 1000)), usuario_id=usuario_id)

    def acao_admin(request: Request, quem: Usuario, alvo_id: int, tipo: str, fazer):
        alvo = repo.buscar_usuario(alvo_id)
        if not alvo:
            raise HTTPException(404, "Conta não encontrada.")
        try:
            resultado = fazer(alvo)
        except ErroAutenticacao as e:
            raise erro_auth(e)
        evento(tipo, request, quem, detalhe=f"conta: {alvo.email}")
        return resultado

    @app.post("/admin/contas/{usuario_id}/senha-provisoria", tags=["administração"])
    def admin_senha(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        """Gera uma senha provisória (mostrada uma vez). A pessoa troca no próximo acesso."""
        if usuario_id == quem.id:
            raise HTTPException(400, "Para a sua própria conta, use \"Trocar senha\".")
        def fazer(alvo):
            _, provisoria = auth.redefinir_senha(alvo.id)
            return {"email": alvo.email, "senha_provisoria": provisoria}
        return acao_admin(request, quem, usuario_id, "admin_gerou_senha_provisoria", fazer)

    @app.post("/admin/contas/{usuario_id}/aprovar", tags=["administração"])
    def admin_aprovar(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        return acao_admin(request, quem, usuario_id, "admin_aprovou_conta",
                          lambda alvo: {"ok": bool(auth.aprovar(alvo.id))})

    @app.post("/admin/contas/{usuario_id}/recusar", tags=["administração"])
    def admin_recusar(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        return acao_admin(request, quem, usuario_id, "admin_recusou_conta",
                          lambda alvo: {"ok": bool(auth.recusar(alvo.id))})

    @app.post("/admin/contas/{usuario_id}/desbloquear", tags=["administração"])
    def admin_desbloquear(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        return acao_admin(request, quem, usuario_id, "admin_desbloqueou",
                          lambda alvo: {"ok": bool(auth.desbloquear(alvo.id))})

    @app.post("/admin/contas/{usuario_id}/desativar", tags=["administração"])
    def admin_desativar(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        return acao_admin(request, quem, usuario_id, "admin_desativou_conta",
                          lambda alvo: {"ok": bool(auth.definir_ativo(alvo.id, False, quem))})

    @app.post("/admin/contas/{usuario_id}/reativar", tags=["administração"])
    def admin_reativar(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        return acao_admin(request, quem, usuario_id, "admin_reativou_conta",
                          lambda alvo: {"ok": bool(auth.definir_ativo(alvo.id, True, quem))})

    @app.post("/admin/contas/{usuario_id}/remover-2fa", tags=["administração"])
    def admin_remover_2fa(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        return acao_admin(request, quem, usuario_id, "admin_removeu_duas_etapas",
                          lambda alvo: {"ok": bool(auth.remover_2fa(alvo.id))})

    @app.post("/admin/contas/{usuario_id}/desconectar", tags=["administração"])
    def admin_desconectar(usuario_id: int, request: Request, quem: Usuario = Depends(admin_atual)):
        def fazer(alvo):
            auth.encerrar_sessoes(alvo.id)
            return {"ok": True}
        return acao_admin(request, quem, usuario_id, "admin_desconectou_conta", fazer)

    # ------------------------------------------------------------ utilidades

    def nota_json(n: Nota) -> dict:
        return {
            "id": n.id,
            "numero_dps": n.numero_dps,
            "numero_nfse": n.numero_nfse,
            "numero": n.numero,
            "situacao": n.situacao,
            "chave_acesso": n.chave_acesso,
            "servico": n.codigo_servico,
            "tomador": {"tipo": n.tomador_tipo, "documento": n.tomador_documento, "nome": n.tomador_nome},
            "descricao": n.descricao,
            "valor": regras.centavos_para_texto(n.valor_centavos),
            "iss": regras.centavos_para_texto(n.iss_centavos),
            "mensagem": n.mensagem,
            "emitida_em": n.emitida_em,
            "cancelada_em": n.cancelada_em,
            "motivo_cancelamento": n.motivo_cancelamento,
            "competencia": n.competencia,
            "iss_retido": bool(n.iss_retido),
            "informacoes_complementares": n.info_compl,
            "ibscbs": json.loads(n.ibscbs) if n.ibscbs else None,
            "origem": n.origem,
            "pdf": f"/app/{n.cliente_id}/notas/{n.id}/pdf",
            "xml": f"/app/{n.cliente_id}/notas/{n.id}/xml",
        }

    def cliente_ou_404(cliente_id: int):
        cliente = repo.buscar_cliente(cliente_id)
        if not cliente:
            raise HTTPException(404, "Empresa não encontrada.")
        return cliente

    def traduzir_erro(erro: regras.ErroDeNegocio) -> HTTPException:
        if isinstance(erro, (ClienteNaoEncontrado, NotaNaoEncontrada)):
            return HTTPException(404, str(erro))
        if isinstance(erro, RejeitadaPelaPrefeitura):
            return HTTPException(502, {"mensagem": str(erro), "detalhes": erro.mensagens})
        if isinstance(erro, regras.ServicoNaoLiberado):
            return HTTPException(403, str(erro))
        return HTTPException(422, str(erro))

    # ------------------------------------------------------------ catálogo

    @app.get("/catalogo/servicos", tags=["catálogo"])
    def listar_catalogo(_: Usuario = Depends(contador_atual)):
        return list(carregar_catalogo().values())

    # ------------------------------------------------------------ contador

    @app.post("/contador/clientes", status_code=201, tags=["contador"])
    def criar_cliente(dados: NovoCliente, request: Request, usuario: Usuario = Depends(contador_atual)):
        if usuario.papel == "autonomo" and repo.listar_clientes(contador_id=usuario.id):
            raise HTTPException(409, "Sua conta já tem uma empresa cadastrada.")
        cnpj = regras.limpar_documento(dados.cnpj)
        if dados.opcao_simples == "3" and dados.p_tot_trib_sn is None and servico.config.ambiente != "simulacao":
            raise HTTPException(422, "Informe o percentual aproximado de tributos do Simples Nacional.")
        try:
            doc = regras.validar_documento(cnpj)
        except regras.DocumentoInvalido:
            raise HTTPException(422, "CNPJ da empresa inválido.")
        if doc.tipo != "CNPJ":
            raise HTTPException(422, "Informe o CNPJ da empresa.")
        try:
            cliente = repo.criar_cliente(
                cnpj=cnpj,
                razao_social=dados.razao_social.strip(),
                municipio_ibge=dados.municipio_ibge,
                municipio_nome=dados.municipio_nome.strip(),
                aliquota_iss=str(dados.aliquota_iss),
                opcao_simples=dados.opcao_simples,
                prazo_cancelamento_dias=dados.prazo_cancelamento_dias,
                p_tot_trib_sn=str(dados.p_tot_trib_sn) if dados.p_tot_trib_sn is not None else None,
                reg_ap_trib_sn=dados.reg_ap_trib_sn,
                contador_id=usuario.id,
            )
        except Exception as erro:  # sqlite3.IntegrityError
            if "UNIQUE" in str(erro):
                raise HTTPException(409, "Você já cadastrou esta empresa.")
            raise
        if dados.abertura:
            repo.definir_abertura(cliente.id, dados.abertura)
            cliente = repo.buscar_cliente(cliente.id)
        if usuario.papel == "autonomo":
            repo.atualizar_usuario(usuario.id, cliente_id=cliente.id)  # a empresa é a própria pessoa
        evento("empresa_cadastrada", request, usuario, detalhe=f"{cliente.razao_social} ({cnpj})")
        return cliente.publico()

    @app.get("/contador/clientes", tags=["contador"])
    def listar_clientes(usuario: Usuario = Depends(contador_atual)):
        from datetime import timedelta
        hoje = datetime.now(timezone(timedelta(hours=-3))).date().isoformat()
        vencidas = repo.guias_vencidas_por_cliente(usuario.id, hoje)
        hoje_d = date.fromisoformat(hoje)
        faturado = repo.faturamento_ano_por_cliente(usuario.id, hoje_d.year)
        saida = []
        for c in repo.listar_clientes(contador_id=usuario.id):
            total = faturado.get(c.id, 0)
            saida.append({**c.publico(), "servicos_liberados": len(repo.servicos_liberados(c.id)),
                          "guias_vencidas": vencidas.get(c.id, 0),
                          "cert_dias": regras.dias_para_vencer(c.cert_validade, hoje_d) if c.cert_pfx_cifrado else None,
                          "faturamento_ano_centavos": total,
                          "limite_mei": regras.situacao_limite(total, regras.limite_mei(hoje_d.year, c.abertura)[0])
                          if c.opcao_simples == "2" else None})
        return saida

    @app.post("/contador/clientes/{cliente_id}/certificado", tags=["contador"])
    def enviar_certificado(cliente_id: int, dados: EnvioCertificado, request: Request,
                           usuario: Usuario = Depends(dono_do_cliente)):
        """Recebe o .pfx (em base64) e a senha; confere e guarda criptografado."""
        limitar(request)
        cliente = cliente_ou_404(cliente_id)
        try:
            pfx = base64.b64decode(dados.arquivo_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "Arquivo inválido. Envie o .pfx do certificado A1.")
        try:
            cifrado = preparar_certificado(pfx, dados.senha, cliente.cnpj)
        except ErroCertificado as e:
            raise HTTPException(422, str(e))
        atualizado = repo.guardar_certificado(
            cliente_id, cifrado["pfx_cifrado"], cifrado["senha_cifrada"], cifrado["validade"], cifrado["titular"])
        evento("certificado_enviado", request, usuario, detalhe=cliente.razao_social)
        return atualizado.publico()

    @app.delete("/contador/clientes/{cliente_id}/certificado", tags=["contador"])
    def remover_certificado(cliente_id: int, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        cliente = cliente_ou_404(cliente_id)
        evento("certificado_removido", request, usuario, detalhe=cliente.razao_social)
        return repo.remover_certificado(cliente_id).publico()

    @app.delete("/contador/clientes/{cliente_id}", status_code=204, tags=["contador"])
    def remover_empresa(cliente_id: int, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        """Remove a empresa da carteira do contador (com as notas guardadas no EmitHub)."""
        if usuario.papel != "contador":
            raise HTTPException(403, "Só o contador pode remover uma empresa.")
        cliente = cliente_ou_404(cliente_id)
        notas = repo.contar_notas(cliente_id)
        repo.remover_cliente(cliente_id)
        evento("empresa_removida", request, usuario,
               detalhe=f"{cliente.razao_social} ({cliente.cnpj}) · {notas} nota(s) apagada(s) do EmitHub")
        return Response(status_code=204)

    # ------------------------------------------------------------ consulta CNPJ

    @app.get("/consulta/cnpj/{cnpj}", tags=["consulta"])
    def consultar_cnpj(cnpj: str, request: Request, usuario: Usuario = Depends(usuario_atual)):
        """Dados públicos da Receita (nome, município, atividade, regime)."""
        if not limitador_consultas.permitir(f"cnpj:{usuario.id}"):
            raise HTTPException(429, "Muitas consultas seguidas. Aguarde um minuto.")
        try:
            doc = regras.validar_documento(cnpj)
        except regras.DocumentoInvalido:
            raise HTTPException(422, "CNPJ inválido.")
        if doc.tipo != "CNPJ":
            raise HTTPException(422, "Consulta disponível só para CNPJ.")
        try:
            return {"cnpj": doc.numero, **consulta_cnpj.consultar(doc.numero)}
        except CnpjNaoEncontrado as e:
            raise HTTPException(404, str(e))
        except ConsultaIndisponivel as e:
            raise HTTPException(503, str(e))

    @app.get("/contador/clientes/{cliente_id}/servicos", tags=["contador"])
    def ver_servicos_do_cliente(cliente_id: int, _: Usuario = Depends(dono_do_cliente)):
        cliente_ou_404(cliente_id)
        liberados = {s["codigo"]: s for s in repo.servicos_liberados(cliente_id)}
        return [
            {**s, "liberado": s["codigo"] in liberados,
             "apelido": (liberados.get(s["codigo"]) or {}).get("apelido"),
             "codigo_municipal": (liberados.get(s["codigo"]) or {}).get("codigo_municipal"),
             **({k: liberados[s["codigo"]].get(k) for k in ("nbs", "cind_op", "cclass_trib")} if s["codigo"] in liberados else {})}
            for s in carregar_catalogo().values()
        ]

    @app.get("/contador/servicos/mais-usados", tags=["contador"])
    def servicos_mais_usados(usuario: Usuario = Depends(contador_atual)):
        """Os serviços que o escritório mais libera nas suas empresas (aparecem primeiro)."""
        return repo.servicos_mais_usados(usuario.id)

    @app.post("/contador/clientes/{cliente_id}/servicos/importar-xml", tags=["contador"])
    def importar_servicos_xml(cliente_id: int, dados: ArquivosXml, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        """Lê XMLs de notas antigas da empresa e devolve os serviços que ela já emitia (nada é liberado sozinho)."""
        if not limitador_consultas.permitir(f"xml:{usuario.id}"):
            raise HTTPException(429, "Muitas importações seguidas. Espere um minuto.")
        cliente = cliente_ou_404(cliente_id)
        arquivos = []
        for a in dados.arquivos:
            try:
                conteudo = base64.b64decode(a.conteudo_base64, validate=True)
            except (binascii.Error, ValueError):
                raise HTTPException(400, f"{a.nome}: arquivo inválido.")
            if len(conteudo) > importar_xml.LIMITE_BYTES:
                raise HTTPException(413, f"{a.nome}: arquivo grande demais (máximo 1 MB).")
            arquivos.append((a.nome, conteudo))
        resultado = importar_xml.analisar(arquivos, carregar_catalogo(), cliente.cnpj, cliente.aliquota_iss)
        resultado["ja_importadas"] = repo.contar_notas_externas(cliente_id)
        evento("servicos_importados_xml", request, usuario, detalhe=f"empresa {cliente_id} · {len(arquivos)} XML · {len(resultado['servicos'])} serviço(s)")
        return resultado

    @app.post("/contador/clientes/{cliente_id}/importacao", tags=["contador"])
    def salvar_importacao(cliente_id: int, dados: NotasImportadas, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        """Guarda as notas lidas dos XMLs: entram no faturamento do ano e os clientes viram "clientes salvos" no app."""
        cliente_ou_404(cliente_id)
        novas = repo.guardar_notas_externas(cliente_id, [n.model_dump() for n in dados.notas])
        evento("notas_importadas", request, usuario, detalhe=f"empresa {cliente_id} · {novas} nota(s) importada(s)")
        return {"novas": novas, "total": repo.contar_notas_externas(cliente_id)}

    @app.delete("/contador/clientes/{cliente_id}/importacao", status_code=204, tags=["contador"])
    def desfazer_importacao(cliente_id: int, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        """Apaga as notas importadas de XML desta empresa (as emitidas pelo EmitHub não mudam)."""
        cliente_ou_404(cliente_id)
        repo.apagar_notas_externas(cliente_id)
        evento("notas_importadas_apagadas", request, usuario, detalhe=f"empresa {cliente_id}")
        return Response(status_code=204)

    @app.get("/contador/clientes/{cliente_id}/importacao", tags=["contador"])
    def ver_importacao(cliente_id: int, _: Usuario = Depends(dono_do_cliente)):
        return {"total": repo.contar_notas_externas(cliente_id)}

    @app.get("/app/{cliente_id}/clientes-salvos", tags=["app da empresa"])
    def clientes_salvos(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        """Clientes das notas importadas de XML (os das notas do EmitHub o app já conhece)."""
        servicos = {x["codigo"] for x in repo.servicos_liberados(cliente_id)}
        return [{**c, "valor": regras.centavos_para_texto(c.pop("valor_centavos")),
                 "codigo_servico": c["codigo_servico"] if c["codigo_servico"] in servicos else None}
                for c in repo.clientes_das_notas_externas(cliente_id)]

    @app.get("/contador/clientes/{cliente_id}/servicos/sugeridos", tags=["contador"])
    def servicos_sugeridos(cliente_id: int, usuario: Usuario = Depends(dono_do_cliente)):
        """Serviços que combinam com as atividades (CNAE) da empresa na Receita."""
        cliente = cliente_ou_404(cliente_id)
        if not limitador_consultas.permitir(f"cnpj:{usuario.id}"):
            raise HTTPException(429, "Muitas consultas seguidas. Aguarde um minuto.")
        try:
            dados = consulta_cnpj.consultar(cliente.cnpj)
        except (CnpjNaoEncontrado, ConsultaIndisponivel) as e:
            return {"cnaes": [], "erro": str(e)}
        cnaes = [dados.get("cnae_principal") or {}] + list(dados.get("cnaes_secundarios") or [])
        return {"cnaes": servicos_por_cnae([c for c in cnaes if c.get("codigo")])}

    @app.get("/catalogo/{codigo}/ibscbs", tags=["catálogo"])
    def opcoes_reforma_tributaria(codigo: str, _: Usuario = Depends(contador_atual)):
        """NBS, cIndOp e classificações tributárias possíveis para o serviço (Anexo VIII)."""
        if codigo not in carregar_catalogo():
            raise HTTPException(404, "Serviço fora da lista nacional.")
        return {**opcoes_ibscbs(codigo), "sugerido": ibscbs_sugerido(codigo)}

    @app.put("/contador/clientes/{cliente_id}/servicos", tags=["contador"])
    def liberar_servicos(cliente_id: int, dados: ListaServicos, _: Usuario = Depends(dono_do_cliente)):
        """Define a lista COMPLETA de serviços que o cliente pode emitir."""
        cliente_ou_404(cliente_id)
        catalogo = carregar_catalogo()
        desconhecidos = [s.codigo for s in dados.servicos if s.codigo not in catalogo]
        invalidos = [s.codigo_municipal for s in dados.servicos
                     if s.codigo_municipal and not (len(s.codigo_municipal) == 3 and s.codigo_municipal.isdigit())]
        if invalidos:
            raise HTTPException(422, "O código municipal tem 3 números (ex.: 001).")
        if desconhecidos:
            raise HTTPException(422, f"Códigos fora da lista nacional: {', '.join(desconhecidos)}")
        def rtc(s):
            sug = ibscbs_sugerido(s.codigo)
            return (s.nbs or sug["nbs"], s.cind_op or sug["cind_op"], s.cclass_trib or sug["cclass_trib"])
        repo.definir_servicos_liberados(
            cliente_id,
            [(s.codigo, (s.apelido or catalogo[s.codigo]["descricao"]).strip(), s.codigo_municipal or None, *rtc(s))
             for s in dados.servicos],
        )
        return repo.servicos_liberados(cliente_id)

    @app.get("/contador/clientes/{cliente_id}/notas", tags=["contador"])
    def notas_do_cliente(cliente_id: int, _: Usuario = Depends(dono_do_cliente)):
        cliente_ou_404(cliente_id)
        return [nota_json(n) for n in repo.listar_notas(cliente_id)]

    @app.get("/contador/clientes/{cliente_id}/acessos", tags=["contador"])
    def acessos_da_empresa(cliente_id: int, _: Usuario = Depends(dono_do_cliente)):
        cliente_ou_404(cliente_id)
        return [
            {"id": u.id, "nome": u.nome, "email": u.email, "aguardando_primeiro_acesso": bool(u.trocar_senha)}
            for u in repo.usuarios_da_empresa(cliente_id)
        ]

    @app.post("/contador/clientes/{cliente_id}/acessos", tags=["contador"])
    def criar_acesso(cliente_id: int, dados: NovoAcesso, request: Request,
                     quem: Usuario = Depends(dono_do_cliente)):
        if quem.papel == "autonomo":
            raise HTTPException(403, "Na conta de MEI/autônomo, você mesmo emite as notas.")
        """Cria ou redefine o acesso da empresa. A senha provisória aparece
        uma única vez e precisa ser trocada no primeiro acesso."""
        cliente_ou_404(cliente_id)
        try:
            usuario, provisoria = auth.criar_acesso_empresa(cliente_id, dados.nome, dados.email)
        except ErroAutenticacao as e:
            raise erro_auth(e)
        evento("acesso_empresa_criado", request, quem, detalhe=f"{usuario.email} → {cliente_ou_404(cliente_id).razao_social}")
        return {"email": usuario.email, "nome": usuario.nome, "senha_provisoria": provisoria}

    # ------------------------------------------------------------ app da empresa

    @app.get("/app/{cliente_id}", tags=["app da empresa"])
    def dados_da_empresa(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        """Nome, alíquota e prazo de cancelamento (para as telas do app)."""
        c = cliente_ou_404(cliente_id)
        return {
            "id": c.id,
            "razao_social": c.razao_social,
            "municipio_nome": c.municipio_nome,
            "aliquota_iss": c.aliquota_iss,
            "prazo_cancelamento_dias": c.prazo_cancelamento_dias,
            "opcao_simples": c.opcao_simples,
            "tem_certificado": bool(c.cert_pfx_cifrado),
        }

    @app.get("/contador/clientes/{cliente_id}/servicos/{codigo}/prefeitura", tags=["contador"])
    def conferir_servico_na_prefeitura(cliente_id: int, codigo: str, request: Request,
                                       usuario: Usuario = Depends(dono_do_cliente)):
        """Pergunta ao governo se o município da empresa aceita este código de serviço."""
        cliente = cliente_ou_404(cliente_id)
        if codigo not in carregar_catalogo():
            raise HTTPException(404, "Serviço fora da lista nacional.")
        if not limitador_consultas.permitir(f"prefeitura:{usuario.id}"):
            raise HTTPException(429, "Muitas consultas seguidas. Aguarde um minuto.")
        try:
            cert = servico.certificados.para(cliente)
        except ErroCertificado as e:
            raise HTTPException(422, str(e))
        r = servico.sefin.consultar_servico_municipio(cliente.municipio_ibge, codigo, cert)
        return {"codigo": codigo, "municipio_ibge": cliente.municipio_ibge, "administrado": r.administrado,
                "conveniado": r.conveniado, "aliquotas": r.aliquotas, "mensagens": r.mensagens,
                "codigos_municipais": r.codigos_municipais}

    @app.get("/app/{cliente_id}/servicos", tags=["app da empresa"])
    def servicos_para_emitir(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        """Só os serviços liberados pelo contador."""
        cliente_ou_404(cliente_id)
        return [{"codigo": s["codigo"], "apelido": s["apelido"]} for s in repo.servicos_liberados(cliente_id)]

    def endereco_do_tomador(documento: str | None) -> dict | None:
        # Tomador com CNPJ: o endereço vem da Receita. Ele é exigido para o grupo IBS/CBS ir
        # na nota (E0239). Se a consulta falhar, a nota sai sem esse grupo (opcional em 2026).
        doc_tomador = regras.somente_digitos(documento) if documento else ""
        if len(doc_tomador) != 14:
            return None
        try:
            return consulta_cnpj.consultar(doc_tomador).get("endereco")
        except Exception as erro:  # consulta é ajuda, nunca impede a emissão
            print(f"[emissao] endereço do tomador indisponível: {erro}", flush=True)
            return None

    @app.post("/app/{cliente_id}/notas", status_code=201, tags=["app da empresa"])
    def emitir_nota(cliente_id: int, dados: NovaNota, request: Request, usuario: Usuario = Depends(autorizar_empresa)):
        try:
            nota = servico.emitir(
                cliente_id,
                codigo_servico=dados.codigo_servico,
                tomador_documento=dados.tomador_documento,
                tomador_nome=dados.tomador_nome,
                valor=dados.valor,
                descricao=dados.descricao,
                competencia=dados.competencia,
                iss_retido=dados.iss_retido,
                chave_envio=dados.chave_envio,
                info_compl=dados.informacoes_complementares,
                tomador_endereco=endereco_do_tomador(dados.tomador_documento),
            )
        except NotaEmProcessamento as erro:
            return JSONResponse({"processando": True, "mensagem": str(erro), "nota": nota_json(erro.nota)}, 202)
        except regras.ErroDeNegocio as erro:
            raise traduzir_erro(erro)
        evento("nota_emitida", request, usuario, detalhe=f"nº {nota.numero}, R$ {regras.centavos_para_texto(nota.valor_centavos).replace('.', ',')}")
        return nota_json(nota)

    # ------------------------------------------------------------ notas recorrentes

    def emitir_recorrente(rec: dict, chave: str) -> tuple[str, int | None]:
        try:
            nota = servico.emitir(
                rec["cliente_id"],
                codigo_servico=rec["codigo_servico"],
                tomador_documento=rec["tomador_documento"],
                tomador_nome=rec["tomador_nome"],
                valor=regras.centavos_para_texto(rec["valor_centavos"]),
                descricao=rec["descricao"],
                competencia=None,  # hoje
                iss_retido=bool(rec["iss_retido"]),
                chave_envio=chave,
                info_compl=rec["info_compl"],
                tomador_endereco=endereco_do_tomador(rec["tomador_documento"]),
            )
        except NotaEmProcessamento as erro:
            return "processando", erro.nota.id
        except regras.ErroDeNegocio as erro:
            raise RuntimeError(str(erro)) from erro
        if nota.situacao == "rejeitada":
            raise RuntimeError(nota.mensagem or "A prefeitura recusou a nota.")
        return nota.situacao, nota.id

    def registrar_recorrente(rec: dict, situacao: str, mensagem: str) -> None:
        detalhe = f"empresa {rec['cliente_id']} · {rec['tomador_nome']} · R$ {regras.centavos_para_texto(rec['valor_centavos']).replace('.', ',')}"
        evento("nota_recorrente_emitida" if situacao != "erro" else "nota_recorrente_falhou",
               detalhe=detalhe + (f" · {mensagem}" if mensagem else ""))

    def rodar_recorrentes(cliente_id: int | None = None) -> list[dict]:
        return recorrentes.processar(repo, emitir_recorrente, cliente_id=cliente_id, avisar=registrar_recorrente)

    def recorrencia_json(rec: dict) -> dict:
        hoje = recorrentes.agora_brasil()
        nota = repo.buscar_nota(rec["ultima_nota_id"]) if rec.get("ultima_nota_id") else None
        erro_do_mes = rec.get("ultimo_erro") if rec.get("ultimo_mes") == recorrentes.mes_de(hoje) else None
        return {
            "id": rec["id"], "codigo_servico": rec["codigo_servico"],
            "tomador": {"documento": rec["tomador_documento"], "nome": rec["tomador_nome"]},
            "valor": regras.centavos_para_texto(rec["valor_centavos"]),
            "descricao": rec["descricao"], "informacoes_complementares": rec["info_compl"],
            "iss_retido": bool(rec["iss_retido"]), "dia": rec["dia"], "ativa": bool(rec["ativa"]),
            "proxima": recorrentes.proxima_data(rec, hoje) if not erro_do_mes else None,
            "erro": erro_do_mes,
            "ultima_nota": {"id": nota.id, "numero": nota.numero, "emitida_em": nota.emitida_em, "situacao": nota.situacao} if nota else None,
        }

    def recorrencia_da_empresa(cliente_id: int, recorrencia_id: int) -> dict:
        rec = repo.buscar_recorrencia(recorrencia_id)
        if not rec or rec["cliente_id"] != cliente_id:
            raise HTTPException(404, "Nota automática não encontrada.")
        return rec

    @app.get("/app/{cliente_id}/recorrencias", tags=["app da empresa"])
    def listar_recorrencias(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        # Abrir a lista também emite as que já venceram (o servidor pode ter ficado parado).
        rodar_recorrentes(cliente_id)
        return [recorrencia_json(r) for r in repo.recorrencias(cliente_id)]

    @app.post("/app/{cliente_id}/recorrencias", status_code=201, tags=["app da empresa"])
    def criar_recorrencia(cliente_id: int, dados: NovaRecorrencia, request: Request, usuario: Usuario = Depends(autorizar_empresa)):
        if len(repo.recorrencias(cliente_id)) >= 50:
            raise HTTPException(400, "Limite de 50 notas automáticas por empresa.")
        try:
            regras.verificar_servico_liberado({x["codigo"] for x in repo.servicos_liberados(cliente_id)}, dados.codigo_servico)
            tomador = regras.validar_documento(dados.tomador_documento)
            centavos = regras.valor_em_centavos(dados.valor)
        except regras.ErroDeNegocio as erro:
            raise traduzir_erro(erro)
        if centavos <= 0:
            raise HTTPException(400, "Informe o valor do serviço.")
        rec = repo.criar_recorrencia(
            cliente_id, usuario.id, codigo_servico=dados.codigo_servico, tomador_documento=tomador.numero,
            tomador_nome=dados.tomador_nome.strip(), valor_centavos=centavos, descricao=(dados.descricao or "").strip() or None,
            info_compl=(dados.informacoes_complementares or "").strip() or None, iss_retido=int(dados.iss_retido), dia=dados.dia)
        repo.atualizar_recorrencia(rec["id"], ultimo_mes=recorrentes.mes_inicial(dados.dia, recorrentes.agora_brasil()))
        evento("nota_recorrente_criada", request, usuario, detalhe=f"{dados.tomador_nome.strip()} · todo dia {dados.dia}")
        return recorrencia_json(repo.buscar_recorrencia(rec["id"]))

    @app.patch("/app/{cliente_id}/recorrencias/{recorrencia_id}", tags=["app da empresa"])
    def mudar_recorrencia(cliente_id: int, recorrencia_id: int, dados: MudancaRecorrencia, request: Request,
                          usuario: Usuario = Depends(autorizar_empresa)):
        rec = recorrencia_da_empresa(cliente_id, recorrencia_id)
        campos: dict = {}
        if dados.ativa is not None:
            campos["ativa"] = int(dados.ativa)
            if dados.ativa and not rec["ativa"]:  # ao reativar, não emite o mês que já passou
                campos["ultimo_mes"] = recorrentes.mes_inicial(dados.dia or rec["dia"], recorrentes.agora_brasil())
        if dados.dia is not None and dados.dia != rec["dia"]:
            campos["dia"] = dados.dia
            hoje = recorrentes.agora_brasil()
            tentou_este_mes = (rec["ultima_tentativa_em"] or "").startswith(recorrentes.mes_de(hoje))
            if not tentou_este_mes:  # a nota deste mês ainda não saiu: vale o novo dia
                campos["ultimo_mes"] = recorrentes.mes_inicial(dados.dia, hoje)
        if dados.valor is not None:
            try:
                campos["valor_centavos"] = regras.valor_em_centavos(dados.valor)
            except regras.ErroDeNegocio as erro:
                raise traduzir_erro(erro)
            if campos["valor_centavos"] <= 0:
                raise HTTPException(400, "Informe o valor do serviço.")
        if dados.descricao is not None:
            campos["descricao"] = dados.descricao.strip() or None
        rec = repo.atualizar_recorrencia(recorrencia_id, **campos)
        evento("nota_recorrente_alterada", request, usuario, detalhe=f"{rec['tomador_nome']} · {'ativa' if rec['ativa'] else 'pausada'} · dia {rec['dia']}")
        return recorrencia_json(rec)

    @app.delete("/app/{cliente_id}/recorrencias/{recorrencia_id}", status_code=204, tags=["app da empresa"])
    def apagar_recorrencia(cliente_id: int, recorrencia_id: int, request: Request, usuario: Usuario = Depends(autorizar_empresa)):
        rec = recorrencia_da_empresa(cliente_id, recorrencia_id)
        repo.apagar_recorrencia(recorrencia_id)
        evento("nota_recorrente_apagada", request, usuario, detalhe=rec["tomador_nome"])
        return Response(status_code=204)

    @app.post("/app/{cliente_id}/recorrencias/{recorrencia_id}/tentar", tags=["app da empresa"])
    def tentar_recorrencia(cliente_id: int, recorrencia_id: int, _: Usuario = Depends(autorizar_empresa)):
        """Depois de corrigir o problema: tenta emitir de novo a nota deste mês."""
        rec = recorrencia_da_empresa(cliente_id, recorrencia_id)
        if not rec["ultimo_erro"] or rec["ultimo_mes"] != recorrentes.mes_de(recorrentes.agora_brasil()):
            raise HTTPException(409, "Não há nota com erro para tentar de novo neste mês.")
        repo.atualizar_recorrencia(recorrencia_id, tentativa=rec["tentativa"] + 1, ultimo_mes=None, ultimo_erro=None)
        rodar_recorrentes(cliente_id)
        return recorrencia_json(repo.buscar_recorrencia(recorrencia_id))

    if agendador:  # notas recorrentes: roda ao ligar o servidor e a cada 20 minutos
        app.state.ligar_agendador = lambda: recorrentes.iniciar_agendador(rodar_recorrentes)

    # ------------------------------------------------------------ contato do escritório (PDF)

    @app.get("/contador/escritorio", tags=["contador"])
    def ver_escritorio(usuario: Usuario = Depends(usuario_atual)):
        if usuario.papel != "contador":
            raise HTTPException(403, "Só para contadores.")
        return repo.escritorio(usuario.id)

    @app.put("/contador/escritorio", tags=["contador"])
    def salvar_escritorio(dados: ContatoEscritorio, request: Request, usuario: Usuario = Depends(usuario_atual)):
        if usuario.papel != "contador":
            raise HTTPException(403, "Só para contadores.")
        limpo = lambda t: (t or "").strip() or None
        salvo = repo.salvar_escritorio(usuario.id, limpo(dados.nome), limpo(dados.telefone), limpo(dados.email))
        evento("escritorio_atualizado", request, usuario)
        return salvo

    def contato_do_escritorio(cliente) -> dict | None:
        if not getattr(cliente, "contador_id", None):
            return None
        dono = repo.buscar_usuario(cliente.contador_id)
        if not dono or dono.papel != "contador":
            return None
        c = repo.escritorio(dono.id)
        return c if any(c.values()) else None

    @app.get("/app/{cliente_id}/escritorio", tags=["app da empresa"])
    def escritorio_da_empresa(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        """Contato do escritório de contabilidade da empresa (vazio se o contador não preencheu)."""
        cliente = repo.buscar_cliente(cliente_id)
        if not cliente:
            raise HTTPException(404, "Empresa não encontrada.")
        return contato_do_escritorio(cliente) or {}

    @app.post("/app/{cliente_id}/notas/{nota_id}/verificar", tags=["app da empresa"])
    def verificar_nota(cliente_id: int, nota_id: int, _: Usuario = Depends(autorizar_empresa)):
        """Para nota que ficou "processando": confere com a prefeitura."""
        try:
            nota = servico.verificar(cliente_id, nota_id)
        except NotaEmProcessamento as erro:
            return JSONResponse({"processando": True, "mensagem": str(erro), "nota": nota_json(erro.nota)}, 202)
        except regras.ErroDeNegocio as erro:
            raise traduzir_erro(erro)
        return nota_json(nota)

    def nota_da_empresa(cliente_id: int, nota_id: int):
        nota = repo.buscar_nota(nota_id)
        if not nota or nota.cliente_id != cliente_id:
            raise HTTPException(404, "Nota não encontrada.")
        return nota

    @app.get("/app/{cliente_id}/notas/{nota_id}/pdf", tags=["app da empresa"])
    def baixar_pdf(cliente_id: int, nota_id: int, _: Usuario = Depends(autorizar_empresa)):
        nota = nota_da_empresa(cliente_id, nota_id)
        if nota.situacao not in ("autorizada", "cancelada"):
            raise HTTPException(409, "Só há PDF de nota autorizada ou cancelada.")
        cliente = cliente_ou_404(cliente_id)
        pdf = gerar_pdf(nota, cliente, servico.config.ambiente, contato=contato_do_escritorio(cliente))
        return RespostaBruta(pdf, media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="nota-{nota.numero:06d}.pdf"',
            "Cache-Control": "no-store",
        })

    @app.get("/app/{cliente_id}/notas/{nota_id}/xml", tags=["app da empresa"])
    def baixar_xml(cliente_id: int, nota_id: int, _: Usuario = Depends(autorizar_empresa)):
        nota = nota_da_empresa(cliente_id, nota_id)
        try:
            nome, conteudo = xml_para_download(nota, servico.config.ambiente)
        except regras.ErroDeNegocio as erro:
            raise traduzir_erro(erro)
        return RespostaBruta(conteudo.encode("utf-8"), media_type="application/xml", headers={
            "Content-Disposition": f'attachment; filename="{nome}"',
            "Cache-Control": "no-store",
        })

    # ------------------------------------------------------------ documentos (guias de imposto)
    MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
             "setembro", "outubro", "novembro", "dezembro"]

    def documento_json(d: dict, base: str) -> dict:
        hoje = datetime.now(timezone.utc).astimezone().date().isoformat()
        situacao = ("pago" if d["pago_em"] else
                    "vencido" if d["vencimento"] and d["vencimento"] < hoje else "a_pagar")
        return {
            "id": d["id"], "tipo": d["tipo"], "tipo_nome": TIPOS_DOCUMENTO.get(d["tipo"], "Documento"),
            "titulo": d["titulo"], "competencia": d["competencia"],
            "valor": regras.centavos_para_texto(d["valor_centavos"]).replace(".", ",") if d["valor_centavos"] else None,
            "vencimento": d["vencimento"], "arquivo_nome": d["arquivo_nome"], "tamanho": d["tamanho"],
            "criado_em": d["criado_em"], "visto_em": d["visto_em"], "pago_em": d["pago_em"], "situacao": situacao,
            "arquivo": f"{base}/{d['id']}/arquivo",
        }

    def documento_do_cliente(cliente_id: int, doc_id: int) -> dict:
        d = repo.buscar_documento(doc_id)
        if not d or d["cliente_id"] != cliente_id:
            raise HTTPException(404, "Documento não encontrado.")
        return d

    def resposta_pdf(d: dict) -> RespostaBruta:
        nome = "".join(ch for ch in d["arquivo_nome"] if ch.isalnum() or ch in "._- ")[:100] or "documento.pdf"
        if not nome.lower().endswith(".pdf"):
            nome += ".pdf"
        return RespostaBruta(repo.arquivo_documento(d["id"]), media_type="application/pdf", headers={
            "Content-Disposition": f'attachment; filename="{nome}"', "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        })

    SITUACOES = {"autorizada", "cancelada", "rejeitada", "processando"}

    def filtros_notas(mes: str | None, cliente_id: int | None, situacao: str | None):
        if mes and not (len(mes) == 7 and mes[4] == "-" and mes.replace("-", "").isdigit()):
            raise HTTPException(422, "Mês inválido. Use AAAA-MM.")
        if situacao and situacao not in SITUACOES:
            raise HTTPException(422, "Situação inválida.")
        return mes or None, cliente_id or None, situacao or None

    @app.get("/contador/notas", tags=["contador"])
    def notas_do_escritorio(mes: str | None = None, cliente_id: int | None = None, situacao: str | None = None,
                            usuario: Usuario = Depends(contador_atual)):
        """Todas as notas das empresas do contador, com filtros de mês, empresa e situação."""
        mes, cliente_id, situacao = filtros_notas(mes, cliente_id, situacao)
        nomes = {c.id: c.razao_social for c in repo.listar_clientes(usuario.id)}
        if cliente_id and cliente_id not in nomes:
            raise HTTPException(404, "Empresa não encontrada.")
        notas = repo.notas_do_contador(usuario.id, mes, cliente_id, situacao)
        return [{**nota_json(n), "cliente_id": n.cliente_id, "empresa": nomes.get(n.cliente_id, "")} for n in notas]

    def planilha_notas(notas, clientes) -> str:
        """CSV (separado por ;) com uma linha por nota, para conferir ou importar no sistema contábil."""
        reais = lambda c: f"{(c or 0) / 100:.2f}".replace(".", ",")  # noqa: E731
        linhas = ["Empresa;CNPJ da empresa;Número;Data;Competência;Cliente;CPF/CNPJ do cliente;Código do serviço;"
                  "Valor (R$);ISS (R$);ISS retido;Situação;Chave de acesso"]
        for n in sorted(notas, key=lambda x: (x.cliente_id, x.numero_dps)):
            c = clientes[n.cliente_id]
            campos = [c.razao_social, c.cnpj, f"{n.numero}", n.emitida_em[:10], n.competencia or "",
                      n.tomador_nome, n.tomador_documento, n.codigo_servico, reais(n.valor_centavos),
                      reais(n.iss_centavos), "sim" if n.iss_retido else "não", n.situacao, n.chave_acesso or ""]
            linhas.append(";".join(str(x).replace(";", ",") for x in campos))
        return "\ufeff" + "\r\n".join(linhas) + "\r\n"

    @app.get("/contador/notas/planilha.csv", tags=["contador"])
    def planilha_do_escritorio(mes: str | None = None, cliente_id: int | None = None, usuario: Usuario = Depends(contador_atual)):
        mes, cliente_id, _ = filtros_notas(mes, cliente_id, None)
        clientes = {c.id: c for c in repo.listar_clientes(usuario.id)}
        notas = [n for n in repo.notas_do_contador(usuario.id, mes, cliente_id, None, limite=5000)
                 if n.situacao in ("autorizada", "cancelada")]
        return RespostaBruta(planilha_notas(notas, clientes).encode("utf-8"), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="notas-{mes or "todas"}.csv"', "Cache-Control": "no-store"})

    @app.get("/contador/notas/arquivos.zip", tags=["contador"])
    def baixar_notas_do_escritorio(mes: str | None = None, cliente_id: int | None = None, tipo: str = "ambos",
                                   usuario: Usuario = Depends(contador_atual)):
        """Um .zip com o PDF e/ou o XML das notas autorizadas e canceladas do filtro (uma pasta por empresa)."""
        import io
        import re
        import zipfile
        mes, cliente_id, _ = filtros_notas(mes, cliente_id, None)
        if tipo not in ("pdf", "xml", "ambos"):
            raise HTTPException(422, "Tipo inválido.")
        clientes = {c.id: c for c in repo.listar_clientes(usuario.id)}
        if cliente_id and cliente_id not in clientes:
            raise HTTPException(404, "Empresa não encontrada.")
        notas = [n for n in repo.notas_do_contador(usuario.id, mes, cliente_id, None, limite=500)
                 if n.situacao in ("autorizada", "cancelada")]
        if not notas:
            raise HTTPException(404, "Nenhuma nota autorizada ou cancelada nesse filtro.")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            for n in notas:
                c = clientes[n.cliente_id]
                pasta = re.sub(r"[^\w\- ]", "", c.razao_social).strip()[:60] or f"empresa-{c.id}"
                base = f"{pasta}/nota-{n.numero:06d}" + ("-cancelada" if n.situacao == "cancelada" else "")
                if tipo in ("pdf", "ambos"):
                    z.writestr(base + ".pdf", gerar_pdf(n, c, servico.config.ambiente, contato=contato_do_escritorio(c)))
                if tipo in ("xml", "ambos"):
                    try:
                        _, conteudo = xml_para_download(n, servico.config.ambiente)
                        z.writestr(base + ".xml", conteudo)
                    except regras.ErroDeNegocio:
                        pass
            z.writestr(f"planilha-notas-{mes or 'todas'}.csv", planilha_notas(notas, clientes))
        nome = f"notas-{mes or 'todas'}.zip"
        return RespostaBruta(buffer.getvalue(), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{nome}"', "Cache-Control": "no-store"})

    @app.get("/contador/resumo", tags=["contador"])
    def resumo_do_escritorio(usuario: Usuario = Depends(contador_atual)):
        """Números do mês para o topo do painel: notas, valor, guias e empresas prontas."""
        from datetime import timedelta
        hoje = datetime.now(timezone(timedelta(hours=-3))).date()
        inicio_mes = hoje.replace(day=1)
        inicio_ant = (inicio_mes - timedelta(days=1)).replace(day=1)
        dia_ant = min(hoje.day, (inicio_mes - timedelta(days=1)).day)
        fim_comparavel_ant = inicio_ant.replace(day=dia_ant)
        desde = min(inicio_ant, hoje - timedelta(days=13)).isoformat()
        notas = repo.notas_autorizadas_do_contador(usuario.id, desde)
        dias = [(hoje - timedelta(days=13 - i)) for i in range(14)]
        por_dia = {d.isoformat(): [0, 0] for d in dias}
        mes, ant = [0, 0], [0, 0]
        for n in notas:
            d = n["emitida_em"][:10]
            if d in por_dia:
                por_dia[d][0] += 1
                por_dia[d][1] += n["valor_centavos"]
            if d >= inicio_mes.isoformat():
                mes[0] += 1
                mes[1] += n["valor_centavos"]
            elif inicio_ant.isoformat() <= d <= fim_comparavel_ant.isoformat():
                ant[0] += 1
                ant[1] += n["valor_centavos"]
        guias = repo.guias_do_contador(usuario.id)
        pendentes = [g for g in guias if not g["pago_em"]]
        vencidas = [g for g in pendentes if g["vencimento"] and g["vencimento"] < hoje.isoformat()]
        clientes = repo.listar_clientes(usuario.id)
        prontas = sum(1 for c in clientes if c.cert_pfx_cifrado and repo.servicos_liberados(c.id))
        sem_cert = sum(1 for c in clientes if not c.cert_pfx_cifrado)
        dias_cert = [regras.dias_para_vencer(c.cert_validade, hoje) for c in clientes if c.cert_pfx_cifrado]
        faturado = repo.faturamento_ano_por_cliente(usuario.id, hoje.year)
        meis = [regras.situacao_limite(faturado.get(c.id, 0), regras.limite_mei(hoje.year, c.abertura)[0])
                for c in clientes if c.opcao_simples == "2"]
        return {
            "certificados": {"vencendo": sum(1 for d in dias_cert if d is not None and 0 <= d <= regras.DIAS_AVISO_CERTIFICADO),
                             "vencidos": sum(1 for d in dias_cert if d is not None and d < 0)},
            "meis": {"total": len(meis), "atencao": sum(1 for m in meis if m["nivel"] == "atencao"),
                     "passaram": sum(1 for m in meis if m["nivel"] in ("passou", "grave"))},
            "mes": hoje.month, "ano": hoje.year,
            "notas": {"total": mes[0], "anterior": ant[0]},
            "valor": {"total_centavos": mes[1], "anterior_centavos": ant[1]},
            "serie": [{"dia": d.isoformat(), "notas": por_dia[d.isoformat()][0], "valor_centavos": por_dia[d.isoformat()][1]} for d in dias],
            "guias": {"pendentes": len(pendentes), "vencidas": len(vencidas), "enviadas": len(guias)},
            "empresas": {"total": len(clientes), "prontas": prontas, "sem_certificado": sem_cert},
        }

    # ------------------------------------------------------------ resumo do ano

    def resumo_ano(cliente, ano: int | None) -> dict:
        from datetime import timedelta
        hoje = datetime.now(timezone(timedelta(hours=-3))).date()
        ano = ano or hoje.year
        if not 2020 <= ano <= hoje.year:
            raise HTTPException(422, "Ano inválido.")
        meses = repo.faturamento_por_mes(cliente.id, ano)
        total = sum(m["valor_centavos"] for m in meses)
        notas = sum(m["notas"] for m in meses)
        if cliente.opcao_simples == "2" and not cliente.abertura:
            try:  # limite proporcional no ano de abertura: a data vem da Receita (uma vez)
                abertura = (consulta_cnpj.consultar(cliente.cnpj) or {}).get("abertura")
                if abertura:
                    repo.definir_abertura(cliente.id, abertura)
                    cliente = repo.buscar_cliente(cliente.id)
            except Exception as erro:  # a consulta é ajuda; sem ela usa o limite cheio
                print(f"[resumo-ano] abertura indisponível: {erro}", flush=True)
        # média só a partir do primeiro mês com nota no EmitHub (ou da abertura do CNPJ, se foi depois)
        com_nota = [m["mes"] for m in meses if m["notas"]]
        primeiro_mes = max(com_nota[0] if com_nota else 1,
                           int(cliente.abertura[5:7]) if cliente.abertura and cliente.abertura[:4] == f"{ano:04d}" else 1)
        ultimo_mes = hoje.month if ano == hoje.year else 12
        meses_ativos = max(1, ultimo_mes - primeiro_mes + 1)
        mei = None
        if cliente.opcao_simples == "2":
            limite, proporcional = regras.limite_mei(ano, cliente.abertura)
            mei = {**regras.situacao_limite(total, limite), "proporcional": proporcional, "abertura": cliente.abertura}
        return {"ano": ano, "total_centavos": total, "notas": notas,
                "media_mensal_centavos": round(total / meses_ativos), "meses": meses, "mei": mei,
                "importadas": sum(m.get("importadas", 0) for m in meses),
                "observacao": "Soma das notas autorizadas emitidas pelo EmitHub (sem as canceladas)"
                + (" e das notas importadas de XML." if any(m.get("importadas") for m in meses) else ".")}

    @app.get("/contador/clientes/{cliente_id}/resumo-ano", tags=["contador"])
    def resumo_ano_contador(cliente_id: int, ano: int | None = None, _: Usuario = Depends(dono_do_cliente)):
        return resumo_ano(cliente_ou_404(cliente_id), ano)

    @app.get("/app/{cliente_id}/resumo-ano", tags=["app da empresa"])
    def resumo_ano_empresa(cliente_id: int, ano: int | None = None, _: Usuario = Depends(autorizar_empresa)):
        return resumo_ano(cliente_ou_404(cliente_id), ano)

    @app.get("/contador/clientes/{cliente_id}/resumo-ano.csv", tags=["contador"])
    def resumo_ano_planilha(cliente_id: int, ano: int | None = None, _: Usuario = Depends(dono_do_cliente)):
        cliente = cliente_ou_404(cliente_id)
        r = resumo_ano(cliente, ano)
        nomes = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
                 "setembro", "outubro", "novembro", "dezembro"]
        reais = lambda c: f"{c / 100:.2f}".replace(".", ",")  # noqa: E731
        linhas = [f"Empresa;{cliente.razao_social}", f"CNPJ;{cliente.cnpj}", f"Ano;{r['ano']}", "", "Mês;Notas;Faturamento (R$)"]
        linhas += [f"{nomes[m['mes'] - 1]};{m['notas']};{reais(m['valor_centavos'])}" for m in r["meses"]]
        linhas += [f"Total;{r['notas']};{reais(r['total_centavos'])}", "", r["observacao"]]
        if r["mei"]:
            linhas.append(f"Limite do MEI no ano;;{reais(r['mei']['limite_centavos'])}")
        corpo = "\ufeff" + "\r\n".join(linhas) + "\r\n"  # BOM: o Excel abre com acentos certos
        return RespostaBruta(corpo.encode("utf-8"), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": f'attachment; filename="faturamento-{cliente.cnpj}-{r["ano"]}.csv"',
            "Cache-Control": "no-store"})

    # ------------------------------------------------------------ notas recebidas (ADN)

    def recebida_json(cliente_id: int, d: dict) -> dict:
        return {**d, "xml": f"/contador/clientes/{cliente_id}/recebidas/{d['id']}/xml"}

    @app.get("/contador/clientes/{cliente_id}/recebidas", tags=["contador"])
    def listar_recebidas(cliente_id: int, mes: str | None = None, _: Usuario = Depends(dono_do_cliente)):
        cliente = cliente_ou_404(cliente_id)
        mes, _c, _s = filtros_notas(mes, None, None)
        notas = repo.notas_recebidas(cliente_id, mes)
        return {"notas": [recebida_json(cliente_id, n) for n in notas], "buscado_em": cliente.adn_buscado_em,
                "total_centavos": sum(n["valor_centavos"] or 0 for n in notas if n["situacao"] != "cancelada")}

    @app.post("/contador/clientes/{cliente_id}/recebidas/buscar", tags=["contador"])
    def buscar_recebidas(cliente_id: int, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        from .recebidas import buscar
        cliente = cliente_ou_404(cliente_id)
        if not limitador_consultas.permitir(f"adn:{cliente_id}"):
            raise HTTPException(429, "Aguarde um minuto antes de buscar de novo.")
        try:
            cert = servico.certificados.para(cliente)
            resultado = buscar(repo, servico.sefin, cert, cliente)
        except ErroCertificado as erro:
            raise HTTPException(422, str(erro))
        except regras.ErroDeNegocio as erro:
            raise HTTPException(502, str(erro))
        evento("notas_recebidas_buscadas", request, usuario, detalhe=f"{cliente.razao_social}: {resultado['novas']} novas")
        return resultado

    @app.get("/contador/clientes/{cliente_id}/recebidas/{recebida_id}/xml", tags=["contador"])
    def xml_recebida(cliente_id: int, recebida_id: int, _: Usuario = Depends(dono_do_cliente)):
        d = repo.xml_nota_recebida(cliente_id, recebida_id)
        if not d:
            raise HTTPException(404, "Nota não encontrada.")
        return RespostaBruta(d["xml"].encode("utf-8"), media_type="application/xml", headers={
            "Content-Disposition": f'attachment; filename="recebida-{d["chave"] or recebida_id}.xml"', "Cache-Control": "no-store"})

    @app.get("/contador/clientes/{cliente_id}/recebidas/arquivos.zip", tags=["contador"])
    def zip_recebidas(cliente_id: int, mes: str | None = None, _: Usuario = Depends(dono_do_cliente)):
        import io
        import zipfile
        cliente_ou_404(cliente_id)
        mes, _c, _s = filtros_notas(mes, None, None)
        notas = repo.notas_recebidas(cliente_id, mes)
        if not notas:
            raise HTTPException(404, "Nenhuma nota recebida nesse mês.")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
            for n in notas:
                d = repo.xml_nota_recebida(cliente_id, n["id"])
                z.writestr(f"recebida-{d['chave'] or n['id']}" + ("-cancelada" if n["situacao"] == "cancelada" else "") + ".xml", d["xml"])
        return RespostaBruta(buffer.getvalue(), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="notas-recebidas-{mes or "todas"}.zip"', "Cache-Control": "no-store"})

    @app.get("/contador/clientes/{cliente_id}/documentos", tags=["contador"])
    def listar_documentos_contador(cliente_id: int, _: Usuario = Depends(dono_do_cliente)):
        base = f"/contador/clientes/{cliente_id}/documentos"
        return [documento_json(d, base) for d in repo.listar_documentos(cliente_id)]

    @app.post("/contador/clientes/{cliente_id}/documentos", status_code=201, tags=["contador"])
    def enviar_documento(cliente_id: int, dados: NovoDocumento, request: Request,
                         usuario: Usuario = Depends(dono_do_cliente)):
        """Contador envia uma guia (PDF) para a empresa ver e pagar pelo app."""
        if usuario.papel != "contador":
            raise HTTPException(403, "Só o contador envia guias para a empresa.")
        try:
            arquivo = base64.b64decode(dados.arquivo_base64, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(422, "Arquivo inválido. Envie um PDF.")
        if not arquivo.startswith(b"%PDF"):
            raise HTTPException(422, "Envie o arquivo em PDF.")
        if len(arquivo) > LIMITE_DOCUMENTO:
            raise HTTPException(413, "O PDF passa de 5 MB. Envie um arquivo menor.")
        valor = None
        if dados.valor and dados.valor.strip():
            try:
                valor = regras.valor_em_centavos(dados.valor)
            except regras.ErroDeNegocio:
                raise HTTPException(422, "Valor inválido. Use, por exemplo, 350,00.")
        titulo = (dados.titulo or "").strip()
        if not titulo:
            titulo = TIPOS_DOCUMENTO[dados.tipo]
            if dados.competencia:
                ano, mes = dados.competencia.split("-")
                titulo += f" de {MESES[int(mes) - 1]}/{ano}"
        d = repo.criar_documento(cliente_id, dados.tipo, titulo, dados.competencia, valor, dados.vencimento,
                                 dados.arquivo_nome, arquivo, usuario.id,
                                 datetime.now(timezone.utc).isoformat(timespec="seconds"))
        evento("documento_enviado", request, usuario, detalhe=f"empresa {cliente_id}: {titulo}")
        return documento_json(d, f"/contador/clientes/{cliente_id}/documentos")

    @app.get("/contador/clientes/{cliente_id}/documentos/{doc_id}/arquivo", tags=["contador"])
    def baixar_documento_contador(cliente_id: int, doc_id: int, _: Usuario = Depends(dono_do_cliente)):
        return resposta_pdf(documento_do_cliente(cliente_id, doc_id))

    @app.delete("/contador/clientes/{cliente_id}/documentos/{doc_id}", status_code=204, tags=["contador"])
    def apagar_documento(cliente_id: int, doc_id: int, request: Request, usuario: Usuario = Depends(dono_do_cliente)):
        d = documento_do_cliente(cliente_id, doc_id)
        repo.apagar_documento(doc_id)
        evento("documento_apagado", request, usuario, detalhe=f"empresa {cliente_id}: {d['titulo']}")
        return Response(status_code=204)

    @app.get("/app/{cliente_id}/documentos", tags=["app da empresa"])
    def listar_documentos_app(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        base = f"/app/{cliente_id}/documentos"
        return [documento_json(d, base) for d in repo.listar_documentos(cliente_id)]

    @app.get("/app/{cliente_id}/documentos/{doc_id}/arquivo", tags=["app da empresa"])
    def baixar_documento_app(cliente_id: int, doc_id: int, usuario: Usuario = Depends(autorizar_empresa)):
        d = documento_do_cliente(cliente_id, doc_id)
        if usuario.papel == "empresa" and not d["visto_em"]:
            d = repo.atualizar_documento(doc_id, visto_em=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        return resposta_pdf(d)

    @app.post("/app/{cliente_id}/documentos/{doc_id}/pago", tags=["app da empresa"])
    def marcar_documento_pago(cliente_id: int, doc_id: int, dados: MarcarPago, request: Request,
                              usuario: Usuario = Depends(autorizar_empresa)):
        d = documento_do_cliente(cliente_id, doc_id)
        agora = datetime.now(timezone.utc).isoformat(timespec="seconds")
        campos = {"pago_em": agora if dados.pago else None}
        if not d["visto_em"]:
            campos["visto_em"] = agora
        d = repo.atualizar_documento(doc_id, **campos)
        evento("documento_pago" if dados.pago else "documento_nao_pago", request, usuario,
               detalhe=f"empresa {cliente_id}: {d['titulo']}")
        return documento_json(d, f"/app/{cliente_id}/documentos")

    limitador_assistente = LimitadorTentativas(limite=20, janela=60)

    @app.post("/assistente", tags=["assistente"])
    def conversar_com_assistente(dados: ConversaAssistente, usuario: Usuario = Depends(usuario_atual)):
        """Assistente do EmitHub. Só monta rascunhos; quem emite ou cancela é a pessoa, no app."""
        if usuario.papel == "admin":
            raise HTTPException(404, "Não encontrado.")
        if not limitador_assistente.permitir(f"assistente:{usuario.id}"):
            raise HTTPException(429, "Muitas mensagens seguidas. Aguarde um minuto.")
        cliente_id = usuario.cliente_id if usuario.papel in ("empresa", "autonomo") else dados.cliente_id
        empresa = None
        servicos_lib: list[dict] = []
        notas: list[dict] = []
        if cliente_id is not None:
            autorizar_empresa(cliente_id, usuario)  # mesma regra de acesso do app
            c = cliente_ou_404(cliente_id)
            empresa = {"razao_social": c.razao_social, "municipio": c.municipio_nome,
                       "aliquota_iss": str(c.aliquota_iss), "prazo_cancelamento_dias": c.prazo_cancelamento_dias,
                       "regime": {"1": "fora do Simples", "2": "MEI", "3": "Simples Nacional"}.get(c.opcao_simples, "")}
            catalogo_ = carregar_catalogo()
            servicos_lib = [{"codigo": s["codigo"], "apelido": s["apelido"],
                             "descricao": catalogo_.get(s["codigo"], {}).get("descricao", "")}
                            for s in repo.servicos_liberados(cliente_id)]
            for n in repo.listar_notas(cliente_id)[:15]:
                notas.append({"id": n.id, "numero": str(n.numero).zfill(6), "cliente": n.tomador_nome,
                              "valor": regras.centavos_para_texto(n.valor_centavos).replace(".", ","),
                              "situacao": n.situacao, "data": (n.emitida_em or "")[:10]})

        def cnpj_para_ia(numero: str) -> dict:
            if not limitador_consultas.permitir(f"cnpj:{usuario.id}"):
                return {}
            return consulta_cnpj.consultar(numero)

        ctx = assistente.Contexto(
            papel=usuario.papel, nome=usuario.nome.split()[0] if usuario.nome else "", ambiente=servico.config.ambiente,
            hoje=datetime.now(timezone.utc).astimezone().date(), empresa=empresa, servicos=servicos_lib,
            notas=notas, catalogo=carregar_catalogo(), consultar_cnpj=cnpj_para_ia)
        return assistente.responder(ctx, [m.model_dump() for m in dados.mensagens])

    @app.get("/app/{cliente_id}/notas", tags=["app da empresa"])
    def minhas_notas(cliente_id: int, _: Usuario = Depends(autorizar_empresa)):
        cliente_ou_404(cliente_id)
        return [nota_json(n) for n in repo.listar_notas(cliente_id)]

    @app.post("/app/{cliente_id}/notas/{nota_id}/cancelar", tags=["app da empresa"])
    def cancelar_nota(cliente_id: int, nota_id: int, dados: PedidoCancelamento,
                      request: Request, usuario: Usuario = Depends(autorizar_empresa)):
        try:
            nota = servico.cancelar(cliente_id, nota_id, dados.motivo, dados.texto)
        except regras.ErroDeNegocio as erro:
            raise traduzir_erro(erro)
        evento("nota_cancelada", request, usuario, detalhe=f"nº {nota.numero}")
        return nota_json(nota)

    @app.post("/app/{cliente_id}/notas/trazer", tags=["app da empresa"], status_code=201)
    def trazer_nota(cliente_id: int, dados: NotaExterna, request: Request,
                    usuario: Usuario = Depends(autorizar_empresa)):
        """Traz uma NFS-e emitida em outro sistema (pela chave de acesso ou pelo XML), para ver,
        baixar e cancelar pelo EmitHub."""
        if not (dados.chave or dados.xml):
            raise HTTPException(400, "Cole a chave de acesso ou escolha o XML da nota.")
        try:
            nota = servico.trazer_nota_externa(cliente_id, chave=dados.chave, xml=dados.xml)
        except regras.ErroDeNegocio as erro:
            raise traduzir_erro(erro)
        evento("nota_trazida", request, usuario, detalhe=f"chave {nota.chave_acesso}")
        return nota_json(nota)

    return app


app = criar_app(agendador=True)
