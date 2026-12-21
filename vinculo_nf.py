"""Vínculo automático pedido do app ↔ nota do ERP (Sollis, 21/12/2026).

O faturamento emite a nota no Athenas e não precisa voltar ao painel para digitar o número: na leitura do ERP
(carga/athenas.py, de hora em hora e logo depois de faturar), o pedido em aberto que tem UMA nota com os mesmos
produtos e quantidades é faturado sozinho, com o número dela. Fica no histórico do pedido ("automático") e se
desfaz como qualquer faturamento (cancelar o faturamento).

Só fatura sozinho quando não há dúvida:
  - mesma empresa e mesmo cliente; nota emitida no dia do pedido ou até JANELA_DIAS depois;
  - exatamente os mesmos produtos, com as mesmas quantidades (faturamento parcial fica para a pessoa);
  - a nota não está em outro pedido e serve para UM pedido só (dois pedidos iguais do mesmo cliente: ninguém);
  - o pedido não espera autorização de preço e não é venda direta.
Fora disso a nota aparece só como SUGESTÃO na fila (as que batem os itens primeiro).
"""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

USUARIO = {'id': None, 'nome': 'Leitura do ERP'}
JANELA_DIAS = 15          # nota muito depois do pedido pode ser outra compra igual (cliente recorrente)
TOL = Decimal('0.001')


def _qtd(v):
    return Decimal(str(v or 0))


def itens_iguais(a, b):
    """{codprod: qtd} × {codprod: qtd}: mesmos produtos, mesmas quantidades. Produto sem código nunca bate."""
    if not a or set(a) != set(b) or None in a:
        return False
    return all(abs(_qtd(a[k]) - _qtd(b[k])) <= TOL for k in a)


def candidatas(ped, notas, usadas):
    """Notas que podem ser do pedido (mesma empresa/cliente, a partir do dia do pedido, não usadas), cada uma com
    `itens_iguais` e `diferenca` (valor da nota − total do pedido). As que batem os itens primeiro."""
    out = []
    for n in notas:
        if n['empresa'] != ped['empresa'] or n['codcli'] != ped['codcli'] or n['data'] < ped['dia'] \
                or (n['empresa'], str(n['numero'])) in usadas:
            continue
        iguais = itens_iguais(ped['itens'], n['itens'])
        out.append({**n, 'itens_iguais': iguais, 'diferenca': round(float(n['valor'] or 0) - float(ped['total'] or 0), 2)})
    out.sort(key=lambda x: (not x['itens_iguais'], abs(x['diferenca']), x['data']))
    return out


def casar(pedidos, notas, usadas):
    """{pedido_id: nota} dos que faturam sozinhos (regra do cabeçalho)."""
    exatas = {}
    por_nota = defaultdict(list)
    for p in pedidos:
        if p.get('autorizacao') == 'pendente' or p.get('venda_direta'):
            continue
        fim = p['dia'] + timedelta(days=JANELA_DIAS)
        ok = [n for n in candidatas(p, notas, usadas) if n['itens_iguais'] and n['data'] <= fim]
        exatas[p['id']] = ok
        for n in ok:
            por_nota[(n['empresa'], n['idmaster'])].append(p['id'])
    return {pid: ok[0] for pid, ok in exatas.items()
            if len(ok) == 1 and len(por_nota[(ok[0]['empresa'], ok[0]['idmaster'])]) == 1}


# ───────────────────────────── banco ─────────────────────────────

def notas_usadas(app_cur):
    """(empresa, número) das notas já registradas em algum pedido."""
    app_cur.execute("SELECT empresa, nf FROM pedido WHERE nf IS NOT NULL")
    return {(int(emp), n.strip()) for emp, nfs in app_cur.fetchall() for n in nfs.split(',') if n.strip()}


def carregar_notas(ana_cur, codclis, desde):
    """Notas de venda emitidas (com número, não canceladas) dos clientes, com os itens somados por produto."""
    ana_cur.execute("SELECT to_regclass('athenas_nota')")
    if not ana_cur.fetchone()[0] or not codclis:
        return []
    ana_cur.execute("""SELECT n.empresa, n.idmaster, n.numero, n.data, n.valor, n.codcli, i.codprod, sum(i.qt)
                       FROM athenas_nota n JOIN athenas_item i ON i.empresa = n.empresa AND i.idmaster = n.idmaster
                       WHERE n.venda AND NOT coalesce(n.cancelada, false) AND n.numero IS NOT NULL
                         AND n.codcli = ANY(%s) AND n.data >= %s
                       GROUP BY 1, 2, 3, 4, 5, 6, 7""", (list(codclis), desde))
    notas = {}
    for emp, idm, num, data, valor, codcli, codprod, qt in ana_cur.fetchall():
        n = notas.setdefault((emp, idm), {'empresa': int(emp), 'idmaster': idm, 'numero': num, 'data': data,
                                          'valor': valor, 'codcli': codcli, 'itens': {}})
        n['itens'][codprod] = n['itens'].get(codprod, 0) + (qt or 0)
    return list(notas.values())


def pedidos_abertos(app_cur, ids=None):
    """Pedidos em aberto com cliente da base: [{id, empresa, codcli, dia, total, autorizacao, venda_direta, itens}]."""
    where = ["p.status IN ('a_faturar', 'em_faturamento')", "p.codcli IS NOT NULL"]
    args = []
    if ids is not None:
        where.append("p.id = ANY(%s)")
        args.append(list(ids))
    app_cur.execute(f"""SELECT p.id, p.empresa, p.codcli, (p.criado_em AT TIME ZONE 'America/Sao_Paulo')::date, p.total,
                               p.autorizacao, coalesce(p.venda_direta, false), i.codprod, i.qtd
                        FROM pedido p JOIN pedido_item i ON i.pedido_id = p.id
                        WHERE {' AND '.join(where)}""", args)
    peds = {}
    for pid, emp, codcli, dia, total, aut, direta, codprod, qtd in app_cur.fetchall():
        p = peds.setdefault(pid, {'id': pid, 'empresa': int(emp), 'codcli': codcli, 'dia': dia, 'total': total,
                                  'autorizacao': aut, 'venda_direta': direta, 'itens': {}})
        p['itens'][codprod] = p['itens'].get(codprod, 0) + (qtd or 0)
    return list(peds.values())


def faturar_pelo_erp(app, ana):
    """Fatura sozinho o que casou (conexões: banco do app e analítico). Devolve {'abertos', 'faturados', 'pedidos'}."""
    import pedido as ped_mod
    ped_mod.garantir_tabelas(app)
    with app.cursor() as ac:
        peds = pedidos_abertos(ac)
        usadas = notas_usadas(ac)
    app.rollback()
    if not peds:
        return {'abertos': 0, 'faturados': 0, 'pedidos': []}
    with ana.cursor() as cur:
        notas = carregar_notas(cur, {p['codcli'] for p in peds}, min(p['dia'] for p in peds))
    ana.rollback()
    feitos = []
    for pid, nota in sorted(casar(peds, notas, usadas).items()):
        try:
            ped_mod.faturar(app, pid, str(nota['numero']), USUARIO, origem='erp')
            feitos.append((pid, nota['numero']))
        except (ValueError, LookupError) as e:      # mudou enquanto a leitura rodava: fica para a próxima
            app.rollback()
            print(f'[vinculo_nf] pedido {pid}: {e}')
    return {'abertos': len(peds), 'faturados': len(feitos), 'pedidos': feitos}
