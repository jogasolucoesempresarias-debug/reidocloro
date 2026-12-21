"""Complemento da Sollis (21/12/2026): vínculo automático pedido ↔ nota do ERP, venda direta, venda lançada à mão
(NFS-e antigas), custo por produto, Faturado × A faturar com saldo do parcial, carteira compartilhada por divisão e
o código do CNPJ valendo sobre os votos. Bancos TEMPORÁRIOS (nada de dado real)."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest

import comercial_admin as com_mod
import pedido as ped_mod
import vinculo_nf
from carga import athenas
from tests.test_pedidos_analise import conn  # noqa: F401  (banco do app temporário)
from tests.test_vendas_erp import ana  # noqa: F401  (base analítica temporária)

USU = {'id': None, 'nome': 'teste-complemento'}
HOJE = date.today()


# ───────────────────────── vínculo automático (regra pura) ─────────────────────────

def _ped(pid, itens, dia=HOJE, codcli=10, empresa=1, **kw):
    return {'id': pid, 'empresa': empresa, 'codcli': codcli, 'dia': dia, 'total': 300, 'itens': itens, **kw}


def _nota(idm, numero, itens, data=HOJE, codcli=10, empresa=1, valor=300):
    return {'empresa': empresa, 'idmaster': idm, 'numero': numero, 'data': data, 'valor': valor, 'codcli': codcli,
            'itens': itens}


def test_casa_so_quando_nao_ha_duvida():
    p = _ped(1, {5: 10, 6: 2})
    r = vinculo_nf.casar([p], [_nota('a', 100, {5: Decimal('10.000'), 6: 2})], set())
    assert list(r) == [1] and r[1]['numero'] == 100
    # quantidade diferente (parcial), produto a mais, outro cliente, outra empresa, nota antes do pedido: não casa
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 9, 6: 2})], set()) == {}
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 10, 6: 2, 7: 1})], set()) == {}
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 10, 6: 2}, codcli=11)], set()) == {}
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 10, 6: 2}, empresa=2)], set()) == {}
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 10, 6: 2}, data=HOJE - timedelta(days=1))], set()) == {}
    # nota muito depois do pedido (outra compra igual de cliente recorrente): não casa sozinha
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 10, 6: 2}, data=HOJE + timedelta(days=16))], set()) == {}
    # nota já usada em outro pedido
    assert vinculo_nf.casar([p], [_nota('a', 100, {5: 10, 6: 2})], {(1, '100')}) == {}


def test_duas_notas_ou_dois_pedidos_iguais_ficam_para_a_pessoa():
    p1, p2 = _ped(1, {5: 10}), _ped(2, {5: 10})
    n1, n2 = _nota('a', 100, {5: 10}), _nota('b', 101, {5: 10})
    assert vinculo_nf.casar([p1], [n1, n2], set()) == {}          # duas notas iguais para um pedido
    assert vinculo_nf.casar([p1, p2], [n1], set()) == {}          # uma nota serve para dois pedidos
    # pedido aguardando autorização de preço, ou venda direta: nunca fatura sozinho
    assert vinculo_nf.casar([_ped(1, {5: 10}, autorizacao='pendente')], [n1], set()) == {}
    assert vinculo_nf.casar([_ped(1, {5: 10}, venda_direta=True)], [n1], set()) == {}
    # produto sem código no ERP nunca casa
    assert vinculo_nf.casar([_ped(1, {None: 10})], [_nota('a', 100, {None: 10})], set()) == {}


def test_sugestao_poe_a_nota_com_os_mesmos_itens_primeiro():
    p = _ped(1, {5: 10})
    perto = _nota('a', 100, {5: 9}, valor=301)            # valor mais perto, itens diferentes
    igual = _nota('b', 101, {5: 10}, valor=350)
    c = vinculo_nf.candidatas(p, [perto, igual], set())
    assert [x['numero'] for x in c] == [101, 100] and c[0]['itens_iguais'] and not c[1]['itens_iguais']


# ───────────────────────── venda direta e Faturado × A faturar ─────────────────────────

def _pedido(c, itens, codcli=10, codusur=1, empresa=1):
    itens, totais = ped_mod.calcular([{'codprod': cp, 'descricao': f'Produto {cp}', 'unidade': 'L', 'qtd': q,
                                       'preco_ref': pr, 'ipi_pct': 0} for cp, q, pr in itens])
    cab = {'uuid': 'compl-' + uuid.uuid4().hex, 'empresa': empresa, 'codcli': codcli, 'cliente_nome': 'Cliente Dez',
           'cliente_novo': None, 'codusur': codusur, 'vendedor_nome': 'Ana', 'prazo': '30', 'a_vista': False,
           'observacao': None}
    pid, _ = ped_mod.gravar(c, cab, itens, totais, USU)
    return pid


def test_venda_direta_e_desfazer(conn):  # noqa: F811
    pid = _pedido(conn, [(5, 10, 30)])
    assert ped_mod.venda_direta(conn, pid, USU) == 'faturado'
    p = ped_mod.obter(conn, pid)
    assert p['status'] == 'faturado' and p['nf'] is None and p['venda_direta'] is True
    assert [i['qtd_faturada'] for i in p['itens']] == [10.0]
    assert p['eventos'][-1]['evento'] == 'venda_direta'
    with pytest.raises(ValueError):
        ped_mod.venda_direta(conn, pid, USU)                       # já faturado
    ped_mod.cancelar_faturamento(conn, pid, 'não houve a venda', USU)
    p = ped_mod.obter(conn, pid)
    assert p['status'] == 'a_faturar' and p['venda_direta'] is False
    assert p['eventos'][-1]['detalhe']['venda_direta'] is True


def test_venda_direta_respeita_a_autorizacao_de_preco(conn):  # noqa: F811
    pid = _pedido(conn, [(5, 10, 30)])
    with conn.cursor() as cur:
        cur.execute("UPDATE pedido SET autorizacao = 'pendente' WHERE id = %s", (pid,))
    conn.commit()
    with pytest.raises(ValueError, match='autoriza'):
        ped_mod.venda_direta(conn, pid, USU)


def test_faturado_parcial_conta_so_o_faturado_e_o_saldo_fica_a_faturar(conn):  # noqa: F811
    aberto = _pedido(conn, [(5, 10, 10)])                 # 100 a faturar
    parcial = _pedido(conn, [(5, 10, 10), (6, 10, 10)])   # 200: fatura 150, saldo 50
    inteiro = _pedido(conn, [(5, 4, 10)])                 # 40 faturado
    itens = ped_mod.obter(conn, parcial)['itens']
    ped_mod.faturar(conn, parcial, '500', USU, {itens[0]['id']: 10, itens[1]['id']: 5})
    ped_mod.faturar(conn, inteiro, '501', USU)
    k = ped_mod.analise(conn, HOJE - timedelta(days=1), HOJE + timedelta(days=1))['kpis']
    assert k['valor_faturado'] == pytest.approx(190) and k['valor_aberto'] == pytest.approx(150)
    assert k['em_aberto'] == 2 and k['parciais_com_saldo'] == 1
    # o restante faturado: o saldo zera
    ped_mod.faturar(conn, parcial, '502', USU)
    k = ped_mod.analise(conn, HOJE - timedelta(days=1), HOJE + timedelta(days=1))['kpis']
    assert k['valor_faturado'] == pytest.approx(240) and k['valor_aberto'] == pytest.approx(100)
    assert k['parciais_com_saldo'] == 0 and aberto


# ───────────────────────── carga: venda direta, venda à mão, custo, fatura pelo ERP ─────────────────────────

def test_venda_direta_venda_manual_e_custo_entram_na_venda(ana, conn):  # noqa: F811
    pid = _pedido(conn, [(5, 4, 25)])                    # 100, cliente 10, produto 5
    ped_mod.venda_direta(conn, pid, USU)
    with conn.cursor() as cur:
        cur.execute(com_mod.DDL)
        # custo do produto 5: 10 até ontem, 12 a partir de hoje (só empresa 1); antes de 2026 nada
        cur.execute("""INSERT INTO produto_custo (codprod, empresa, custo, desde) VALUES
                         (5, NULL, 10, '2026-01-01'), (5, 1, 12, %s)""", (HOJE,))
    conn.commit()
    with ana.cursor() as cur:
        cur.execute("""INSERT INTO venda_manual (empresa, numero, data, codcli, codprod, qt, valor, origem) VALUES
                         (1, 46, '2026-09-04', 10, 5, 1, 7996.80, 'teste'),
                         (1, 100, '2026-11-02', 10, 5, 1, 999, 'teste')""")   # a 100 o ERP tem: vale a do ERP
        r = athenas.vendas_do_erp(cur, app=conn)
        assert r['servicos_do_app'] == 1 and r['valor_servicos_do_app'] == 100
        assert r['vendas_manuais'] == 1 and r['valor_vendas_manuais'] == 7996.80
        cur.execute("SELECT numnota, dtsaida, vlvenda, vlcustofin FROM faturamento_vendas ORDER BY numtransvenda")
        linhas = cur.fetchall()
    d = {(n, dt): (float(v), float(cu)) for n, dt, v, cu in linhas}
    assert d[(100, date(2026, 11, 2))] == (300.0, 100.0)            # ERP: 10 × custo 10
    assert d[(46, date(2026, 9, 4))] == (7996.80, 10.0)             # à mão: 1 × 10
    assert d[(0, HOJE)] == (100.0, 48.0)                            # venda direta hoje: 4 × 12 (custo da empresa)
    assert (200, date(2026, 11, 5)) in d and d[(200, date(2026, 11, 5))][1] == 0   # produto sem custo


def test_custo_vigente():
    linhas = [(5, None, Decimal(10), date(2026, 1, 1)), (5, 1, Decimal(12), date(2026, 6, 1)),
              (5, None, Decimal(11), date(2026, 6, 1))]
    assert com_mod.custo_vigente(linhas, 5, 1, date(2025, 12, 31)) is None
    assert com_mod.custo_vigente(linhas, 5, 1, date(2026, 3, 1)) == 10
    assert com_mod.custo_vigente(linhas, 5, 1, date(2026, 6, 1)) == 12      # mesmo dia: a da empresa vale mais
    assert com_mod.custo_vigente(linhas, 5, 2, date(2026, 6, 1)) == 11


def test_salvar_e_excluir_custo_vao_para_o_registro(conn):  # noqa: F811
    with conn.cursor() as cur:
        cur.execute(com_mod.DDL)
    conn.commit()
    emps = {1: 'Sollis', 2: 'Active'}
    assert com_mod.salvar_custo(conn, 5, '', '12,50', '2026-12-01', USU, 'teste', 'Polímero', emps) is True
    assert com_mod.salvar_custo(conn, 5, '', '12.5', '2026-12-01', USU, None, 'Polímero', emps) is False   # igual
    with pytest.raises(ValueError):
        com_mod.salvar_custo(conn, 5, '', '0', '2026-12-01', USU, empresas=emps)
    with pytest.raises(ValueError):
        com_mod.salvar_custo(conn, 5, 9, '1', '2026-12-01', USU, empresas=emps)
    rows = com_mod.listar_custos(conn, [{'codprod': 5, 'descricao': 'Polímero', 'na_tabela': True, 'varejo': 25.0}], emps)
    assert rows[0]['custo'] == 12.5 and rows[0]['margem_varejo'] == pytest.approx(0.5)
    com_mod.excluir_custo(conn, rows[0]['historico'][0]['id'], USU, empresas=emps)
    reg = com_mod.historico(conn, 'custo', 5)
    assert [r['depois'] for r in reg] == [None, '12.5']


def test_leitura_do_erp_fatura_o_pedido_que_tem_a_nota(ana, conn):  # noqa: F811
    pid = _pedido(conn, [(5, 10, 30)])                   # cliente 10, empresa 1, 10 do produto 5
    outro = _pedido(conn, [(5, 3, 30)])                  # sem nota que bata
    with ana.cursor() as cur:
        cur.execute("""INSERT INTO athenas_nota (empresa, idmaster, numero, data, tipo_mov, venda, cancelada, valor, codpessoa, codcli)
                       VALUES (1, 'h', 777, %s, 68, true, false, 300, 'P1', 10)""", (HOJE,))
        cur.execute("INSERT INTO athenas_item VALUES (1, 'h', 'X5', 5, 10, 300, 30)")
    ana.commit()
    r = vinculo_nf.faturar_pelo_erp(conn, ana)
    assert r['faturados'] == 1 and r['pedidos'] == [(pid, 777)]
    p = ped_mod.obter(conn, pid)
    assert p['status'] == 'faturado' and p['nf'] == '777'
    ev = p['eventos'][-1]
    assert ev['usuario_nome'] == 'Leitura do ERP' and ev['detalhe']['origem'] == 'erp'
    assert ped_mod.obter(conn, outro)['status'] == 'a_faturar'
    assert vinculo_nf.faturar_pelo_erp(conn, ana)['faturados'] == 0    # a nota já está no pedido: não repete


# ───────────────────────── vínculo do cliente: o CNPJ gravado vale sobre os votos ─────────────────────────

def test_codigo_do_cnpj_vale_sobre_os_votos_da_venda(ana):  # noqa: F811
    with ana.cursor() as cur:
        # a filial (mesmo cliente 10 nas vendas antigas) foi separada no código 11 pelo CNPJ
        cur.execute("""INSERT INTO pcclient (codcli, cliente, fantasia, codusur1, bloqueio) VALUES (11, 'Dez (Norte)', 'Dez (Norte)', 1, 'N');
                       INSERT INTO codigo_map VALUES ('cliente', 'doc:11111111000111', 11)
                         ON CONFLICT (tipo, chave) DO UPDATE SET codigo = EXCLUDED.codigo;
                       INSERT INTO faturamento_vendas (numtransvenda, numnota, dtsaida, codcli, codprod, codfilial, codoper, qt, vlvenda)
                         VALUES (1, 100, '2026-11-02', 10, 5, '1', 'S', 10, 300)""")
        athenas.revincular_da_base(cur)
        cur.execute("SELECT codcli FROM athenas_cliente WHERE cnpj = '11111111000111'")
        assert cur.fetchone()[0] == 11
        cur.execute("SELECT codcli FROM athenas_nota WHERE idmaster = 'a'")
        assert cur.fetchone()[0] == 11


# ───────────────────────── carteira compartilhada por divisão ─────────────────────────

def test_vendedor_da_divisao_ve_o_cliente_marcado(app, monkeypatch):
    import server
    carteira = [{'codcli': 1, 'cliente': 'Do Ana', 'codusur': 1}, {'codcli': 2, 'cliente': 'Do Beto', 'codusur': 2},
                {'codcli': 3, 'cliente': 'Outro', 'codusur': 2}]
    monkeypatch.setattr(server, '_carregar_carteira_full', lambda: carteira)
    monkeypatch.setattr(server, '_com_classe_abc', lambda x: x)
    monkeypatch.setattr(server, '_divisoes_compartilhadas', lambda: {2: {4: 1}})     # serviços do cliente 2 = Ana
    monkeypatch.setattr(server, '_carregar_deptos_map', lambda: {'deptos': {'4': 'SERVICES'}})
    monkeypatch.setattr(server, '_meus_codusur', lambda: [1])
    with app.test_request_context():
        server.session['role'], server.session['codusur'] = 'vendedor', 1
        cart = server._carteira_no_escopo()
    assert [c['codcli'] for c in cart] == [1, 2]
    assert cart[1]['compartilhado_divisao'] == ['SERVICES'] and 'compartilhado_divisao' not in cart[0]
    assert 'compartilhado_divisao' not in carteira[1]                                  # não suja o cache global
