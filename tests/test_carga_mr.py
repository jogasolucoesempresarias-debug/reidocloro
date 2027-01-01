"""Carga do ERP MR Sistemas (carga/mr.py) — dados SINTÉTICOS."""
import os
import sys
import uuid
from datetime import date
from pathlib import Path

import psycopg2
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / 'carga')]
import athenas  # noqa: E402
import mr  # noqa: E402

REGRAS = {'empresas': {'1': {'nome': 'Empresa Teste'}}, 'desde': '2026-01-01', 'vendedor_padrao': 1,
          'divisoes': [['AGUA SANITARIA', 'Água sanitária'], ['CLORO', 'Cloro']]}

ARQUIVOS = {
    # empresa|chave|número|data|tipo|nome do tipo|valor|situação|cancelada|cliente|vendedor
    'notas': ['1|1-10|10|2026-03-01|1|VENDA|110.00|3|0|7|2', '1|1-11|11|2026-04-01|1|VENDA|50.00|0|1|7|2',
              '1|1-12|12|2026-05-01|1|VENDA|30.00|3|0|7|3', '1|1-13|13|2026-06-01|4|VENDA|30.00|3|0|7|3',
              '1|1-14|14|2026-06-02|1|VENDA|99.00|4|0|8|2'],
    'itens': ['1|1-10|100|10|100.00|10', '1|1-11|100|5|50.00|10', '1|1-12|101|3|30.00|10', '1|1-13|101|3|30.00|10',
              '1|1-14|102|1|99.00|99'],
    'clientes': ['7|11.222.333/0001-81|MERCADO UM LTDA|MERCADO UM|RUA A, 1|CENTRO|CIDADE|ES|29000-000|(00) 0000-0000|x|ANA|S|2020-01-01|1',
                 '8|22.333.444/0001-81|LOJA DOIS||RUA B|CENTRO|CIDADE|ES|29000000|2733334444|a@b.c||S|2020-01-01|3',
                 '9||SEM VENDA||||||||||S|2020-01-01|99'],
    'produtos': ['100|ÁGUA SANITÁRIA 2L|CX|2828|0|1.5', '101|CLORO L|L|2828|0|1', '102|ROTULO|UN||0|0'],
    'vendedores': ['1|GERAL|', '2|ANA|', '3|BIA|', '4|SAIU|2025-01-01'],
    'compras': ['1|5|55|2026-02-01|3|FORNECEDOR|101|10|20.00'],
    'notas_extra': ['1|1-10|30 DIAS|2026-03-31|BOLETO', '1|1-12|28/35|2026-05-29,2026-06-05|BOLETO'],
}


@pytest.fixture
def pasta(tmp_path):
    for nome, linhas in ARQUIVOS.items():
        (tmp_path / f'{nome}_1.psv').write_text('\n'.join(linhas) + '\n', encoding='utf-8')
    return tmp_path


@pytest.fixture
def bases(monkeypatch):
    """Banco do app e banco analítico vazios, apagados no fim."""
    from dotenv import load_dotenv
    load_dotenv(ROOT / '.env')
    kw = dict(host=os.getenv('DB_HOST', 'localhost'), port=os.getenv('DB_PORT', '5432'), user=os.getenv('DB_USER', 'postgres'),
              password=os.getenv('DB_PASSWORD', ''))
    nomes = [f'carga_mr_{x}_{uuid.uuid4().hex[:8]}' for x in ('app', 'ana')]
    adm = psycopg2.connect(dbname='postgres', **kw)
    adm.autocommit = True
    for n in nomes:
        adm.cursor().execute(f'CREATE DATABASE "{n}"')
    monkeypatch.setenv('DB_NAME', nomes[0])
    monkeypatch.setenv('ANALYTICS_DB_NAME', nomes[1])
    # `pedido` e afins referenciam o usuário do app
    c = psycopg2.connect(dbname=nomes[0], **kw)
    c.cursor().execute('CREATE TABLE multpel_users (id SERIAL PRIMARY KEY, nome TEXT, email TEXT, role TEXT, ativo BOOLEAN, '
                       'codusur INTEGER, codsupervisor INTEGER)')
    # "tabelas criadas" é guardado por processo; aqui o banco é novo a cada teste
    import cadastro
    import pedido
    import sincronia_clientes
    for m, marca in ((cadastro, '_PRONTO'), (pedido, '_PRONTO'), (sincronia_clientes, '_PRONTO_APP')):
        monkeypatch.setattr(m, marca, False)
    pedido.garantir_tabelas(c)
    c.close()

    def consulta(sql, banco='ana', *args):
        c = psycopg2.connect(dbname=nomes[banco == 'ana'], **kw)
        try:
            with c, c.cursor() as cur:
                cur.execute(sql, args or None)
                return cur.fetchall() if cur.description else None
        finally:
            c.close()
    yield consulta
    for n in nomes:
        adm.cursor().execute(f'DROP DATABASE "{n}" WITH (FORCE)')
    adm.close()


def test_sql_somente_leitura_e_data_validada():
    sql = mr.sql_direto('2026-01-01')
    assert 'READ ONLY' in sql and "N.NFTIPO = 1 AND N.TIPOORCACODIGO IN (1, 4, 11)" in sql
    assert not any(p in sql.upper() for p in ('INSERT ', 'UPDATE ', 'DELETE ', 'EXECUTE ', 'DROP '))
    for bloco in (*mr.BLOCOS, 'compras', 'notas_extra', 'fim'):
        assert f"'#{bloco}'" in sql
    with pytest.raises(ValueError):
        mr.sql_direto("2026-01-01' OR 1=1")


def test_situacao_da_nota(pasta):
    def validas(r):
        return {n['numero'] for n in mr.ler(pasta, r)[0] if not n['cancelada']}
    assert validas(REGRAS) == {10, 12, 13}                                  # 0 = cancelada; 4 = outra situação
    assert validas({**REGRAS, 'situacao_0_e_venda': True}) == {10, 11, 12, 13}


def test_nota_repetida_recusa(pasta):
    arq = pasta / 'notas_1.psv'
    arq.write_text(arq.read_text(encoding='utf-8') + ARQUIVOS['notas'][0] + '\n', encoding='utf-8')
    with pytest.raises(SystemExit):
        mr.ler(pasta, REGRAS)


def test_donos(pasta):
    notas, _, clientes, _, vend = mr.ler(pasta, REGRAS)
    d = mr.donos(notas, clientes, vend, 1)
    assert d == {'7': 3, '8': 3, '9': 1}            # mais notas no ano · só o cadastro · cadastro inválido → padrão


def test_email():
    assert mr._email('undefined [Ana@x.com.br') == 'ana@x.com.br'
    assert mr._email('a@b.c; c@d.e') == 'a@b.c'
    assert mr._email('NAO TEM') == ''


def test_divisao():
    assert mr.divisao_do_produto(' água  sanitária 2L', REGRAS['divisoes']) == 'Água sanitária'
    assert mr.divisao_do_produto('BOMBONA', REGRAS['divisoes']) == 'Outros'


def test_carga_completa_e_repetida(pasta, bases):
    mr.carregar(pasta, REGRAS, aplicar=True)
    venda = "SELECT numnota, codcli, codusur, codprod, vlvenda::float FROM faturamento_vendas ORDER BY 1"
    esperado = bases(venda)
    assert [(r[1], r[2], r[3], r[4]) for r in esperado] == [(7, 2, 100, 100.0), (7, 3, 101, 30.0), (7, 3, 101, 30.0)]
    assert bases("SELECT codprod FROM pcprodut ORDER BY 1") == [(100,), (101,)]       # rótulo nunca vendido fica fora
    assert dict(bases("SELECT codcli, codusur1 FROM pcclient")) == {7: 3, 8: 3, 9: 1}
    assert bases("SELECT telent FROM pcclient WHERE codcli = 7") == [(None,)]          # telefone de zeros não é telefone
    assert bases("SELECT bloqueio FROM pcusuari WHERE codusur = 4") == [('S',)]

    # o dono trocado na plataforma fica, e a venda passada continua de quem vendeu
    bases("UPDATE pcclient SET codusur1 = 2 WHERE codcli = 7")
    mr.carregar(pasta, REGRAS, aplicar=True)
    assert bases(venda) == esperado
    assert bases("SELECT codusur1 FROM pcclient WHERE codcli = 7") == [(2,)]
    mr.carregar(pasta, REGRAS, aplicar=True, recalcular=True)
    assert bases("SELECT codusur1 FROM pcclient WHERE codcli = 7") == [(3,)]


def test_codigo_da_plataforma_nao_colide(pasta, bases):
    mr.carregar(pasta, REGRAS, aplicar=True)
    import sincronia_clientes
    kw = {k: os.getenv(f'DB_{k.upper()}', '') for k in ('host', 'port', 'user', 'password')}
    c = psycopg2.connect(dbname=os.environ['ANALYTICS_DB_NAME'], **kw)
    with c.cursor() as cur:
        assert sincronia_clientes._novo_codigo(cur, '33444555000181') > mr.RESERVA_CLIENTE
    c.close()


def test_sem_aplicar_nao_grava(pasta, bases):
    mr.carregar(pasta, REGRAS)
    assert bases("SELECT to_regclass('faturamento_vendas')") == [(None,)]


def test_textos_do_erp():
    import server
    html = 'nota do Athenas<!--so-athenas--> da Sollis<!--/so-athenas--><!--outro-erp  do mês/outro-erp-->'
    assert server.texto_do_erp(html, 'Athenas') == html
    assert server.texto_do_erp(html, 'ERP') == 'nota do ERP do mês'


def test_base_de_vendas_desligada(client, usuario_admin, clean_redis, monkeypatch):
    import server
    client.post('/api/login', json={'email': usuario_admin['email'], 'senha': usuario_admin['senha']})
    assert client.get('/api/me').json['base_vendas'] is True
    assert client.get('/base-vendas').status_code == 200
    monkeypatch.setattr(server, 'SEM_BASE_VENDAS', True)
    assert client.get('/api/me').json['base_vendas'] is False
    assert client.get('/base-vendas').status_code == 302
    assert client.get('/api/base-vendas').status_code == 404
