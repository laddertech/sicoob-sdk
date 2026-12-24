"""Uma chamada de escrita sai uma vez só, e toda chamada tem tempo limite.

Usa um servidor HTTP local de verdade: o defeito que estes testes cobrem
(uma emissão virar quatro POSTs) não aparece com a sessão simulada.
"""

import threading
import time
from collections import Counter
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

import pytest
import requests

from sicoob.async_boleto import AsyncBoletoAPI
from sicoob.async_client import AsyncAPIClient
from sicoob.auth import OAuth2Client
from sicoob.boleto import BoletoAPI
from sicoob.config import SicoobConfig
from sicoob.conta_corrente import ContaCorrenteAPI
from sicoob.exceptions import (
    BoletoBaixaError,
    BoletoEmissaoError,
    BoletoError,
    MaxRetriesExceededError,
    SicoobError,
)
from sicoob.resilience import (
    ResilientHTTPAdapter,
    ResilientPKCS12Adapter,
    RetryConfig,
)

BOLETO = {
    'numeroCliente': 123456,
    'codigoModalidade': 1,
    'numeroContaCorrente': 987654,
    'codigoEspecieDocumento': 'DM',
    'dataEmissao': '2026-01-10',
    'seuNumero': 'TESTE1',
    'identificacaoEmissaoBoleto': 2,
    'identificacaoDistribuicaoBoleto': 2,
    'valor': 10.0,
    'dataVencimento': '2026-02-10',
    'tipoDesconto': 0,
    'tipoMulta': 0,
    'tipoJurosMora': 3,
    'numeroParcela': 1,
    'pagador': {
        'numeroCpfCnpj': '52998224725',
        'nome': 'PAGADOR FICTICIO',
        'endereco': 'RUA UM',
        'bairro': 'CENTRO',
        'cidade': 'CIDADE',
        'cep': '36570000',
        'uf': 'MG',
    },
}


class Banco:
    """Servidor local que recebe a requisição e responde conforme o modo."""

    def __init__(self) -> None:
        self.modo: str | int = 'derruba'
        self.recebidas: Counter = Counter()
        self.liberar = threading.Event()
        banco = self

        class Handler(BaseHTTPRequestHandler):
            def _responder(self) -> None:
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                banco.recebidas[self.command] += 1
                if banco.modo == 'derruba':
                    self.close_connection = True
                    return
                if banco.modo == 'trava':
                    banco.liberar.wait(10)
                    self.close_connection = True
                    return
                corpo = b'{"mensagens": [{"mensagem": "falha", "codigo": "1"}]}'
                self.send_response(int(banco.modo))
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _responder

            def log_message(self, *args: object) -> None:
                pass

        self.servidor = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.servidor.server_port}'
        threading.Thread(target=self.servidor.serve_forever, daemon=True).start()

    def fechar(self) -> None:
        self.liberar.set()
        self.servidor.shutdown()
        self.servidor.server_close()


@pytest.fixture
def banco() -> Iterator[Banco]:
    b = Banco()
    yield b
    b.fechar()


@pytest.fixture
def oauth(banco: Banco) -> OAuth2Client:
    config = SicoobConfig.config_for('sandbox')
    config.base_url = banco.url
    config.auth_url = f'{banco.url}/token'
    return OAuth2Client(client_id='cliente', config=config)


@pytest.fixture(autouse=True)
def sem_espera_entre_tentativas() -> Iterator[None]:
    with patch.object(RetryConfig, 'calculate_delay', return_value=0):
        yield


FALHAS = ['derruba', 408, 429, 500, 502, 503, 504]


@pytest.mark.parametrize('falha', FALHAS)
def test_emissao_sai_uma_vez(banco, oauth, falha):
    banco.modo = falha
    with pytest.raises(BoletoEmissaoError) as erro:
        BoletoAPI(oauth, oauth.session).emitir_boleto(BOLETO)
    assert banco.recebidas == {'POST': 1}
    # Sem resposta o código é None: quem chama precisa consultar antes de reemitir.
    assert erro.value.code == (None if falha == 'derruba' else falha)


@pytest.mark.parametrize('falha', ['derruba', 503])
def test_baixa_sai_uma_vez(banco, oauth, falha):
    banco.modo = falha
    with pytest.raises(BoletoBaixaError):
        BoletoAPI(oauth, oauth.session).baixar_boleto(1, {}, 'cliente')
    assert banco.recebidas == {'POST': 1}


@pytest.mark.parametrize('metodo', ['POST', 'PUT', 'PATCH', 'DELETE'])
def test_nenhum_metodo_de_escrita_se_repete(banco, oauth, metodo):
    sessao = BoletoAPI(oauth, oauth.session).session
    with pytest.raises(requests.exceptions.ConnectionError):
        sessao.request(metodo, banco.url)
    assert banco.recebidas == {metodo: 1}


@pytest.mark.parametrize('falha', ['derruba', 503])
def test_consulta_continua_se_repetindo(banco, oauth, falha):
    banco.modo = falha
    sessao = BoletoAPI(oauth, oauth.session).session
    with pytest.raises(MaxRetriesExceededError):
        sessao.get(banco.url)
    assert banco.recebidas == {'GET': 4}


def test_adaptador_do_certificado_segue_a_mesma_regra():
    pkcs12 = Mock()
    pkcs12.send.side_effect = requests.exceptions.ConnectionError('caiu')
    adaptador = ResilientPKCS12Adapter(RetryConfig(max_retries=3), pkcs12)

    with pytest.raises(requests.exceptions.ConnectionError):
        adaptador.send(Mock(method='POST'))
    assert pkcs12.send.call_count == 1

    pkcs12.send.reset_mock()
    with pytest.raises(MaxRetriesExceededError):
        adaptador.send(Mock(method='GET'))
    assert pkcs12.send.call_count == 4


def test_repeticao_de_escrita_so_quando_pedida():
    adaptador = ResilientHTTPAdapter(
        RetryConfig(max_retries=1, retry_methods={'get', 'put'})
    )
    with patch('requests.adapters.HTTPAdapter.send') as envio:
        envio.side_effect = requests.exceptions.ConnectionError('caiu')
        with pytest.raises(MaxRetriesExceededError):
            adaptador.send(Mock(method='PUT'))
    assert envio.call_count == 2


def test_emissao_respeita_o_tempo_limite(banco, oauth):
    banco.modo = 'trava'
    oauth.config.boleto_timeout = 0.3
    inicio = time.monotonic()
    with pytest.raises(BoletoEmissaoError) as erro:
        BoletoAPI(oauth, oauth.session).emitir_boleto(BOLETO)
    assert time.monotonic() - inicio < 5
    assert erro.value.code is None
    assert banco.recebidas == {'POST': 1}


def test_token_respeita_o_tempo_limite(banco):
    banco.modo = 'trava'
    config = SicoobConfig.config_for('sandbox')
    config.auth_url = f'{banco.url}/token'
    config.read_timeout = 0.3
    cliente = OAuth2Client(client_id='cliente', config=config)
    inicio = time.monotonic()
    with pytest.raises(requests.exceptions.ReadTimeout):
        cliente.get_access_token('boletos_inclusao')
    assert time.monotonic() - inicio < 5


@pytest.mark.parametrize(
    ('campo', 'chamar'),
    [
        ('boleto_timeout', lambda o: BoletoAPI(o, o.session).emitir_boleto(BOLETO)),
        ('extrato_timeout', lambda o: ContaCorrenteAPI(o, o.session).saldo(1)),
        (
            'extrato_timeout',
            lambda o: ContaCorrenteAPI(o, o.session).transferencia(1.0, 2),
        ),
    ],
)
def test_tempo_limite_por_operacao(oauth, campo, chamar):
    setattr(oauth.config, campo, 77)
    with patch('requests.adapters.HTTPAdapter.send') as envio:
        envio.side_effect = requests.exceptions.InvalidURL('para aqui')
        with pytest.raises((SicoobError, requests.exceptions.InvalidURL)):
            chamar(oauth)
    assert envio.call_args.kwargs['timeout'] == (oauth.config.connect_timeout, 77)


def test_tempo_limite_da_chamada_prevalece(oauth):
    with patch('requests.adapters.HTTPAdapter.send') as envio:
        envio.side_effect = requests.exceptions.InvalidURL('para aqui')
        with pytest.raises(requests.exceptions.InvalidURL):
            oauth.session.post('http://local.invalid', timeout=5)
    assert envio.call_args.kwargs['timeout'] == 5


@pytest.mark.parametrize(
    ('metodo', 'envios'),
    [('POST', 1), ('PUT', 1), ('PATCH', 1), ('DELETE', 1), ('GET', 3)],
)
@pytest.mark.parametrize('falha', [503, 'trava', 'derruba'])
@pytest.mark.asyncio
async def test_cliente_assincrono(banco, oauth, metodo, envios, falha):
    import aiohttp

    banco.modo = falha
    sessao = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=0.3))
    cliente = AsyncAPIClient(oauth, session=sessao)
    try:
        with (
            patch.object(cliente, '_calcular_delay_retry', return_value=0),
            pytest.raises(SicoobError),
        ):
            await cliente._make_request(metodo, banco.url, scope='s')
    finally:
        await sessao.close()
    assert banco.recebidas == {metodo: envios}


@pytest.mark.parametrize(('nosso_numero', 'metodo'), [(None, 'POST'), ('123', 'PUT')])
@pytest.mark.asyncio
async def test_emissao_assincrona_com_sessao_da_biblioteca(
    banco, oauth, nosso_numero, metodo
):
    # o aiohttp reenvia PUT e DELETE sozinho quando a conexão cai
    async with AsyncAPIClient(oauth) as cliente:
        with (
            patch.object(cliente, '_get_headers', return_value={}),
            pytest.raises(BoletoError),
        ):
            await AsyncBoletoAPI(cliente).emitir_boleto(BOLETO, nosso_numero)
    assert banco.recebidas == {metodo: 1}


def test_resposta_404_nao_vai_para_o_log(banco, oauth, caplog):
    api = BoletoAPI(oauth, oauth.session)
    api.logger = Mock()
    banco.modo = 404
    with pytest.raises(BoletoEmissaoError):
        api.emitir_boleto(BOLETO)
    assert 'mensagens' not in str(api.logger.mock_calls)
