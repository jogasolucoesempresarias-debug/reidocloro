"""Comissão de vendas (Sollis, 21/12/2026): taxa por categoria com data, redução abaixo do limite (pedido autorizado ou
decisão na tela), "sem participação" (vale a menor), devolução/estorno no mês em que acontecem, fechamento do mês e
ajuste no primeiro mês aberto. Bancos TEMPORÁRIOS (nada de dado real)."""
from datetime import date, timedelta
from decimal import Decimal

import pytest

import comercial_admin as com_mod
import comissao
import pedido as ped_mod
from tests.conftest import login_as
from tests.test_pedidos_analise import conn  # noqa: F401  (banco do app temporário)
from tests.test_vendas_erp import ana  # noqa: F401  (base analítica temporária)

USU = {'id': None, 'nome': 'teste-comissao'}
# dois meses que já terminaram (o fechamento só aceita mês encerrado)
M1 = (date.today().replace(day=1) - timedelta(days=1)).replace(day=1)
M1 = (M1 - timedelta(days=1)).replace(day=1)
M2 = comissao.proximo_mes(M1)


@pytest.fixture
def bancos(conn, ana):  # noqa: F811
    with conn.cursor() as cur:          # o DDL de cada módulo roda uma vez por processo: aqui vai direto
        cur.execute(com_mod.DDL)
        cur.execute(comissao.DDL)
        # produto 5 (divisão 7, 2%) com limite 10; produto 6 (divisão 6, 4%) sem limite (taxas inventadas)
        cur.execute("""INSERT INTO preco_tabela (codprod, descricao, varejo, col_extra, ativo) VALUES
                       (5, 'Polímero', 12, 10, true), (6, 'Ácido', 30, NULL, true)""")
        cur.execute("""INSERT INTO comissao_taxa (codepto, pct, desde) VALUES (7, 2, '2024-01-01'), (6, 4, '2024-01-01')""")
    conn.commit()
    with ana.cursor() as cur:
        cur.execute("""INSERT INTO pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) VALUES (2, 'Bia', 1, 'R', 'N');
                       INSERT INTO pcprodut (codprod, descricao, codepto, codsec, codfornec, embalagem, revenda)
                         VALUES (6, 'Ácido', 6, 6, 6, 'L', 'S');
                       INSERT INTO athenas_produto (empresa, codproduto, codprod, nome) VALUES (1, 'X6', 6, 'ACIDO');""")
    ana.commit()
    return conn, ana


def _venda(ana, nota, dia, codprod, qt, valor, codusur=1, codcli=10, empresa=1, codepto=None):  # noqa: F811
    codepto = codepto or {5: 7, 6: 6}[codprod]
    with ana.cursor() as cur:
        cur.execute("""INSERT INTO faturamento_vendas (numtransvenda, numnota, dtsaida, codcli, cliente, codusur, codsupervisor,
                       codprod, descricao, codepto, codfilial, codoper, bonific, qt, vlvenda)
                       VALUES (%s,%s,%s,%s,'Cliente Dez',%s,1,%s,%s,%s,%s,'S','N',%s,%s)""",
                    (nota, nota, dia, codcli, codusur, codprod, f'P{codprod}', codepto, str(empresa), qt, valor))
    ana.commit()


def _devolucao(ana, idm, dia, codproduto, valor, tipo='devolucao', original=None, codpessoa='P1'):  # noqa: F811
    with ana.cursor() as cur:
        cur.execute("INSERT INTO athenas_devolucao VALUES (1,%s,%s,%s,%s,%s,%s,%s,%s,1,%s)",
                    (idm, 900, dia, tipo, tipo.upper(), codpessoa, original, codproduto, valor))
    ana.commit()


def _linha(res, **kw):
    return [l for l in res['linhas'] if all(l.get(k) == v for k, v in kw.items())]


# ───────────────────────── regra pura ─────────────────────────

def test_regra_taxa_reducao_e_sem_participacao():
    d = date(2026, 12, 10)
    ctx = {'taxas': {7: [(date(2026, 1, 1), Decimal('2')), (date(2026, 12, 15), Decimal('2.5'))]},
           'excecoes': {}, 'limites': {5: Decimal(10)}, 'decididas': {}, 'por_pedido': {}}
    ln = {'dia': d, 'codepto': 7, 'codcli': 10, 'codprod': 5, 'chave': '1:100', 'preco': Decimal(12)}
    assert comissao.regra_linha(ln, ctx)['pct'] == Decimal(2)                           # taxa nova só a partir do dia 15
    assert comissao.regra_linha({**ln, 'dia': date(2026, 12, 20)}, ctx)['pct'] == Decimal('2.5')
    r = comissao.regra_linha({**ln, 'preco': Decimal(9)}, ctx)                           # abaixo do limite, sem decisão
    assert r['abaixo'] and r['a_decidir'] and r['pct'] == Decimal(2)
    ctx['por_pedido'] = {'1:100': '1/3'}                                                  # o pedido autorizado decidiu 1/3
    r = comissao.regra_linha({**ln, 'preco': Decimal(9)}, ctx)
    assert not r['a_decidir'] and r['reducao_origem'] == 'pedido' and r['pct'] == Decimal('1.3333')
    ctx['decididas'] = {('1:100', 5): '1/2'}                                              # a decisão na tela vale por cima
    assert comissao.regra_linha({**ln, 'preco': Decimal(9)}, ctx)['pct'] == Decimal('1.0000')
    # sem participação de 1,2%: com a redução de 1/2 (1%) vale a menor; sem redução (2%) vale o 1,2%
    ctx['excecoes'] = {10: [{'id': 1, 'codprod': 5, 'pct': Decimal('1.2'), 'desde': date(2026, 1, 1), 'ate': None}]}
    assert comissao.regra_linha({**ln, 'preco': Decimal(9)}, ctx)['pct'] == Decimal('1.0000')
    ctx['decididas'] = {}
    assert comissao.regra_linha(ln, ctx)['pct'] == Decimal('1.2000')
    assert comissao.regra_linha({**ln, 'codprod': 6, 'codepto': 7}, ctx)['pct'] == Decimal(2)       # outro produto
    # a do produto vence a do cliente todo
    ctx['excecoes'][10].append({'id': 2, 'codprod': None, 'pct': Decimal(0), 'desde': date(2026, 1, 1), 'ate': None})
    assert comissao.regra_linha(ln, ctx)['pct'] == Decimal('1.2000')
    assert comissao.regra_linha({**ln, 'codprod': 6}, ctx)['pct'] == Decimal(0)


# ───────────────────────── o mês ─────────────────────────

def test_mes_com_venda_devolucao_e_estorno(bancos):
    app, ana = bancos
    _venda(ana, 100, M1 + timedelta(days=2), 5, 10, 120)            # 12/un: acima do limite → 2%
    _venda(ana, 101, M1 + timedelta(days=3), 6, 2, 60, codusur=2)   # produto 6 da Bia → 4%
    _devolucao(ana, 'D1', M1 + timedelta(days=9), 'X5', 24, original=100)     # devolve parte da nota 100
    _devolucao(ana, 'D2', M1 + timedelta(days=9), 'X6', 30)                   # sem nota original: última venda do produto
    _devolucao(ana, 'E1', M1 + timedelta(days=9), 'X5', 50, tipo='estorno', original=555)   # nota estornada fora das vendas
    res = comissao.calcular(ana, app, M1)
    assert _linha(res, tipo='venda', chave='1:100')[0]['comissao'] == Decimal('2.40')
    assert _linha(res, tipo='venda', chave='1:101')[0]['comissao'] == Decimal('2.40')
    d1 = _linha(res, chave='d1:D1')[0]
    assert d1['codusur'] == 1 and d1['base'] == Decimal(-24) and d1['comissao'] == Decimal('-0.48')
    d2 = _linha(res, chave='d1:D2')[0]
    assert d2['codusur'] == 2 and d2['comissao'] == Decimal('-1.20')
    assert [f['motivo'] for f in res['fora']] == ['a nota estornada não está nas vendas do painel']
    r = comissao.resumo(res, {1: 'Ana', 2: 'Bia'})
    assert r['totais']['total'] == Decimal('3.12') and r['totais']['devolucoes'] == Decimal('-1.68')
    assert {v['nome']: v['total'] for v in r['vendedores']} == {'Ana': Decimal('1.92'), 'Bia': Decimal('1.20')}
    # visão do vendedor: só as linhas dele
    assert {l['codusur'] for l in comissao.resumo(res, {}, codusur=2)['linhas']} == {2}


def test_fechamento_ajuste_e_travas(bancos):
    app, ana = bancos
    _venda(ana, 100, M1 + timedelta(days=2), 5, 10, 90)             # 9/un: ABAIXO do limite (10), venda direta no ERP
    _venda(ana, 101, M1 + timedelta(days=5), 6, 1, 100)
    with pytest.raises(ValueError, match='sem decisão'):
        comissao.fechar(ana, app, M1, USU)
    app.rollback()
    comissao.decidir_reducao(app, M1, '1:100', 5, '1/2', USU)
    total = comissao.fechar(ana, app, M1, USU)
    assert total == Decimal('4.90')                                  # 90 × 1% + 100 × 4%
    with pytest.raises(ValueError, match='fechado'):
        comissao.fechar(ana, app, M1, USU)
    app.rollback()
    with pytest.raises(ValueError, match='ordem'):                   # mês anterior ao fechado: fora de ordem
        comissao.fechar(ana, app, (M1 - timedelta(days=1)).replace(day=1), USU)
    app.rollback()
    with pytest.raises(ValueError, match='terminou'):                # mês corrente ainda não fecha
        comissao.fechar(ana, app, date.today(), USU)
    app.rollback()
    with pytest.raises(ValueError, match='fechado'):
        comissao.decidir_reducao(app, M1, '1:100', 5, '1/3', USU)
    app.rollback()
    with pytest.raises(ValueError, match='fechado'):                 # taxa não muda em mês fechado
        comissao.salvar_taxa(app, 6, 5, M1, USU)
    app.rollback()
    comissao.salvar_taxa(app, 6, 5, M2, USU)                         # a partir do mês aberto, pode
    # depois do fechamento: a nota 101 foi cancelada e o cliente mudou de dono (vai para a Bia)
    with ana.cursor() as cur:
        cur.execute("DELETE FROM faturamento_vendas WHERE numnota = 101")
        cur.execute("UPDATE faturamento_vendas SET codusur = 2")
    ana.commit()
    assert sum(l['comissao'] for l in comissao.calcular(ana, app, M1)['linhas']) == Decimal('4.90')
    _venda(ana, 200, M2 + timedelta(days=1), 6, 1, 100, codusur=2)  # venda de M2 com a taxa nova (5%)
    res = comissao.calcular(ana, app, M2)
    aj = [l for l in res['linhas'] if l['ref_mes'] != M2]
    assert len(aj) == 1 and aj[0]['comissao'] == Decimal('-4.00') and aj[0]['codusur'] == 1   # estorna de quem recebeu
    assert 'cancelada' in aj[0]['obs']
    assert _linha(res, chave='1:200')[0]['comissao'] == Decimal('5.00')
    # M2 só fecha depois de terminar; reabrir só o último fechado
    with pytest.raises(ValueError, match='último'):
        comissao.reabrir(app, M2, USU)
    app.rollback()
    assert comissao.fechar(ana, app, M2, USU) == Decimal('1.00')     # 5,00 da venda − 4,00 do ajuste
    # o ajuste já foi lançado em M2 (e a troca de dono não mexe no que foi pago): o mês seguinte não repete nada
    m3 = comissao.proximo_mes(M2)
    assert [l for l in comissao.calcular(ana, app, m3)['linhas'] if l['ref_mes'] != m3] == []
    comissao.reabrir(app, M2, USU, 'teste')
    comissao.reabrir(app, M1, USU, 'teste')
    assert comissao.meses_fechados(app) == []


def test_sem_participacao_e_pedido_autorizado(bancos):
    app, ana = bancos
    # pedido do app autorizado com redução de 1/3, faturado na nota 300
    with app.cursor() as cur:
        cur.execute("""INSERT INTO pedido (uuid, empresa, codcli, cliente_nome, status, nf, autorizacao, comissao_reducao, total)
                       VALUES ('c1', 1, 10, 'Cliente Dez', 'faturado', '300', 'autorizada', '1/3', 90) RETURNING id""")
    app.commit()
    _venda(ana, 300, M1 + timedelta(days=4), 5, 10, 90)              # 9/un abaixo do limite → 2% × 2/3
    _venda(ana, 301, M1 + timedelta(days=4), 6, 1, 100)              # produto 6: 4%
    res = comissao.calcular(ana, app, M1)
    l300 = _linha(res, chave='1:300')[0]
    assert l300['reducao'] == '1/3' and l300['reducao_origem'] == 'pedido' and l300['comissao'] == Decimal('1.20')
    assert not any(l['a_decidir'] for l in res['linhas'])
    eid = comissao.salvar_excecao(app, {'codcli': 10, 'codprod': 6, 'pct': '0', 'desde': M1.isoformat(),
                                        'cliente_nome': 'Cliente Dez', 'produto_nome': 'Ácido'}, USU)
    res = comissao.calcular(ana, app, M1)
    assert _linha(res, chave='1:301')[0]['comissao'] == Decimal('0.00')
    assert 'sem participação' in _linha(res, chave='1:301')[0]['obs']
    comissao.encerrar_excecao(app, eid, None, USU)                   # nunca valeu em mês fechado: pode excluir
    assert comissao.listar_excecoes(app) == []
    with app.cursor() as cur:                                        # tudo foi para o registro
        cur.execute("SELECT count(*) FROM alteracao_log WHERE entidade = 'comissao'")
        assert cur.fetchone()[0] == 2


# ───────────────────────── carga das devoluções ─────────────────────────

def test_le_devolucoes_do_export(tmp_path):
    from carga import athenas
    (tmp_path / 'devolucoes_1.psv').write_text(
        'ID1|4001|2026-12-03|DEVOLUCAO DE CLIENTES|P7|7001|X5|25.000|1000.00\n'
        'ID2|77|2026-12-04|ESTORNO NFE NAO CANCELADA NO PRAZO LEGAL|P8||X6|10|300.00\n', encoding='utf-8')
    d = athenas.ler_devolucoes(tmp_path, {'empresas': {'1': {}, '2': {}}})
    assert [(x['tipo'], x['nota_original'], x['valor']) for x in d] == [('devolucao', 7001, Decimal('1000.00')),
                                                                        ('estorno', None, Decimal('300.00'))]
    assert athenas.ler_devolucoes(tmp_path / 'nada', {'empresas': {'1': {}}}) is None
    assert "'#devolucoes'" in athenas.sql_direto('2025-01-01')
    # o bloco é opcional: leitura sem ele continua válida
    texto = '\n'.join(['#notas', 'a|b', '#itens', 'a|b', '#clientes', 'a|b', '#produtos', 'a|b', '#fim'])
    assert 'devolucoes' not in athenas.separar_direto(texto)


# ───────────────────────── acesso ─────────────────────────

def test_acesso_a_comissao(client, usuario_vendedor, usuario_supervisor, usuario_admin):
    import server
    comissao._PRONTO = False            # os testes de cima criaram as tabelas em bancos temporários
    login_as(client, usuario_vendedor['email'], usuario_vendedor['senha'])
    server._COMIS_LIB.update(em=0.0)
    if not server._comissao_liberada():
        assert client.get('/api/comissao').status_code == 403
        assert client.get('/comissao').status_code == 302
    assert client.post('/api/comissao/reducao', json={}).status_code == 403
    assert client.post('/api/comissao/fechar', json={}).status_code == 403
    client.get('/logout')
    login_as(client, usuario_supervisor['email'], usuario_supervisor['senha'])
    assert client.post('/api/comissao/taxas', json={'codepto': 1, 'pct': 3, 'desde': '2099-01-01'}).status_code == 403
    assert client.post('/api/comissao/config', json={'vendedor_ve': True}).status_code == 403
    client.get('/logout')


# ───────────────────────── sugestão de custo pela última compra ─────────────────────────

def test_sugestao_de_custo_pela_ultima_compra(ana, tmp_path):  # noqa: F811
    from carga import athenas
    (tmp_path / 'compras_1.psv').write_text(
        'C1|501|2026-11-03|COMPRA DE MERCADORIAS|F1|FORNECEDOR UM|X5|100|1000.00\n'
        'C2|502|2026-12-01|COMPRA DE MERCADORIAS|F1|FORNECEDOR UM|X5|50|600.00\n'
        'C3|900|2026-12-10|COMPRA DE MERCADORIAS|G1|EMPRESA TESTE GRUPO|X5|10|50.00\n', encoding='utf-8')
    compras = athenas.ler_compras(tmp_path, {'empresas': {'1': {}}})
    assert [(c['numero'], c['valor']) for c in compras] == [(501, Decimal('1000.00')), (502, Decimal('600.00')),
                                                            (900, Decimal('50.00'))]
    assert athenas.ler_compras(tmp_path / 'nada', {'empresas': {'1': {}}}) is None
    assert "'#compras'" in athenas.sql_direto('2025-01-01')
    with ana.cursor() as cur:
        athenas.gravar_compras(cur, compras)
        # a compra mais recente é da outra empresa do grupo (preço interno): vale a última de fornecedor de fora
        s = com_mod.sugestoes_custo(cur, ['Empresa Teste Grupo'])
        assert s[5]['1']['custo'] == 12.0 and s[5]['1']['numero'] == 502 and not s[5]['1']['grupo']
        # sem o nome do grupo, a última nota é a que vale
        assert com_mod.sugestoes_custo(cur)[5]['1']['numero'] == 900
        cur.execute("DELETE FROM athenas_compra WHERE numero <> 900")
        s = com_mod.sugestoes_custo(cur, ['Empresa Teste Grupo'])
        assert s[5]['1']['grupo'] and s[5]['1']['custo'] == 5.0     # só compra do grupo: vem marcada
    ana.rollback()


# ───────────────────────── nota desfeita por estorno de NF-e ─────────────────────────

def test_estorno_de_mesmo_valor_tira_a_nota_das_vendas(ana):  # noqa: F811
    from carga import athenas
    d = date.today() - timedelta(days=20)
    with ana.cursor() as cur:
        cur.execute(athenas.DDL)
        cur.execute("""INSERT INTO athenas_nota VALUES
                         (1, 'N1', 700, false, %s, 68, 'VENDA', true, false, 500, 'P1', 10, '1'),
                         (1, 'N2', 701, false, %s, 68, 'VENDA', true, false, 300, 'P1', 10, '1');
                       INSERT INTO athenas_item VALUES (1, 'N1', 'X5', 5, 10, 500, 50), (1, 'N2', 'X5', 5, 6, 300, 50);""",
                    (d, d))
        # estorno da 700 com o mesmo valor; o da 701 aponta a nota certa mas com outro valor (número digitado errado)
        cur.execute("""INSERT INTO athenas_devolucao VALUES
                         (1, 'E1', 9001, %s, 'estorno', 'ESTORNO NFE', 'P1', 700, 'X5', 10, 500),
                         (1, 'E2', 9002, %s, 'estorno', 'ESTORNO NFE', 'P1', 701, 'X5', 6, 7000)""", (d, d))
        n, v = athenas.marcar_estornadas(cur)
        assert (n, v) == (1, Decimal('500.00'))
        cur.execute("SELECT numero, cancelada FROM athenas_nota WHERE numero IN (700, 701) ORDER BY numero")
        assert cur.fetchall() == [(700, True), (701, False)]
        athenas.vendas_do_erp(cur, desde=d - timedelta(days=1))
        cur.execute("SELECT DISTINCT numnota FROM faturamento_vendas WHERE numnota IN (700, 701)")
        assert [r[0] for r in cur.fetchall()] == [701]
        assert athenas.marcar_estornadas(cur) == (0, Decimal(0))   # já cancelada: não conta de novo
    ana.rollback()


# ───────────────────────── base de vendas: prazo, vencimentos e modalidade da nota ─────────────────────────

def test_le_prazo_vencimentos_e_modalidade(tmp_path):
    from carga import athenas
    (tmp_path / 'notas_extra_1.psv').write_text(
        'N1||30 / 60 DIAS||2026-11-30,2026-10-31|BOLETO BANCÁRIO\n'
        'N2|R7|A VISTA|entregar na portaria||DINHEIRO\n', encoding='utf-8')
    x = athenas.ler_notas_extra(tmp_path, {'empresas': {'1': {}}})
    assert x[0]['vencimentos'] == '2026-10-31,2026-11-30' and x[0]['prazo'] == '30 / 60 DIAS' and x[0]['romaneio'] is None
    assert (x[1]['romaneio'], x[1]['obs'], x[1]['vencimentos'], x[1]['modalidade']) == ('R7', 'entregar na portaria', None, 'DINHEIRO')
    assert athenas.ler_notas_extra(tmp_path / 'nada', {'empresas': {'1': {}}}) is None
    assert "'#notas_extra'" in athenas.sql_direto('2025-01-01')
