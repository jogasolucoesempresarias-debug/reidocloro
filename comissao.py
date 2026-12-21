"""Comissão de vendas (Sollis, complemento de 21/12/2026).

Regras combinadas com a Sollis (21/12/2026):
- Base = valor FATURADO do item (o Athenas guarda o item sem IPI e sem frete). Futuramente, pelo recebido.
- Vendedor = o da venda no painel (faturamento_vendas.codusur: dono do cliente, já com a regra "vendedor por
  divisão" de Cadastros). Empresa do grupo não entra (a venda dela fica em faturamento_vendas_interna).
- Taxa pela CATEGORIA (divisão do produto), com data de início (comissao_taxa). Sem taxa = 0 e aparece no aviso.
- Preço abaixo do LIMITE de comissão da tabela: a comissão do item cai 1/3 ou 1/2. Quem decide é o administrador
  (ao autorizar o pedido, pedido.comissao_reducao) ou o administrador/supervisor na tela da comissão
  (comissao_reducao, por nota e produto — vale por cima). Venda feita direto no Athenas abaixo do limite fica
  "a decidir": o mês só fecha depois da decisão. O limite comparado é o da tabela de preços de hoje.
- "Sem participação": cliente + produto (ou o cliente todo) com taxa própria (0% ou 1%), com início e fim
  (comissao_excecao). Coincidindo com a redução, vale a MENOR.
- Devolução de cliente e estorno de NF-e (athenas_devolucao) descontam no mês em que acontecem, com a taxa e o
  vendedor da venda original (achada pelo número da nota; sem ele, a última venda do produto ao cliente).
  Estorno só desconta quando a nota estornada está nas vendas.
- FECHAMENTO: o administrador fecha o mês (comissao_mes + a foto das linhas em comissao_linha). Mês fechado não
  muda. O que mudar depois num mês fechado (nota cancelada, nota que chegou atrasada) entra como AJUSTE no primeiro
  mês aberto, no vendedor que recebeu. Taxa e "sem participação" só mudam a partir do primeiro mês aberto.
- O vendedor vê só a PRÓPRIA comissão, só dos meses fechados, e só depois que o administrador liberar.
"""
import json
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

REDUCOES = {'0': Decimal(0), '1/3': Decimal(1) / Decimal(3), '1/2': Decimal('0.5')}
ROTULO_REDUCAO = {'0': 'sem redução', '1/3': '1/3', '1/2': '1/2'}
TIPOS = {'venda': 'Venda', 'devolucao': 'Devolução', 'estorno': 'Estorno de NF-e'}

DDL = """
CREATE TABLE IF NOT EXISTS comissao_taxa (
    id SERIAL PRIMARY KEY, codepto INTEGER NOT NULL, pct NUMERIC(6,3) NOT NULL, desde DATE NOT NULL,
    usuario_id INTEGER, usuario_nome TEXT, motivo TEXT, em TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE UNIQUE INDEX IF NOT EXISTS ux_comissao_taxa ON comissao_taxa (codepto, desde);
CREATE TABLE IF NOT EXISTS comissao_excecao (
    id SERIAL PRIMARY KEY, codcli INTEGER NOT NULL, codprod INTEGER, pct NUMERIC(6,3) NOT NULL,
    desde DATE NOT NULL, ate DATE, motivo TEXT, cliente_nome TEXT, produto_nome TEXT,
    usuario_id INTEGER, usuario_nome TEXT, em TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE INDEX IF NOT EXISTS ix_comissao_excecao_cli ON comissao_excecao (codcli);
-- decisão da redução por nota e produto (chave da nota: "<empresa>:<número>" ou "t<numtransvenda>")
CREATE TABLE IF NOT EXISTS comissao_reducao (
    chave TEXT NOT NULL, codprod INTEGER NOT NULL, reducao TEXT NOT NULL,
    usuario_id INTEGER, usuario_nome TEXT, em TIMESTAMPTZ NOT NULL DEFAULT NOW(), PRIMARY KEY (chave, codprod));
CREATE TABLE IF NOT EXISTS comissao_mes (
    mes DATE PRIMARY KEY, fechado_em TIMESTAMPTZ NOT NULL DEFAULT NOW(), usuario_id INTEGER, usuario_nome TEXT,
    total NUMERIC(14,2));
-- foto do mês fechado: ref_mes = mês da venda (≠ mes nas linhas de AJUSTE de um mês fechado antes)
CREATE TABLE IF NOT EXISTS comissao_linha (
    mes DATE NOT NULL, ref_mes DATE NOT NULL, tipo TEXT NOT NULL, chave TEXT NOT NULL, codprod INTEGER,
    codusur INTEGER, dia DATE, numnota BIGINT, codfilial TEXT, codcli INTEGER, cliente TEXT, produto TEXT,
    codepto INTEGER, base NUMERIC(14,2), taxa NUMERIC(8,4), reducao TEXT, pct NUMERIC(8,4), comissao NUMERIC(14,2),
    obs TEXT);
CREATE INDEX IF NOT EXISTS ix_comissao_linha_mes ON comissao_linha (mes);
CREATE INDEX IF NOT EXISTS ix_comissao_linha_ref ON comissao_linha (ref_mes);
CREATE TABLE IF NOT EXISTS comissao_config (
    chave TEXT PRIMARY KEY, valor TEXT, usuario_nome TEXT, em TIMESTAMPTZ NOT NULL DEFAULT NOW());
"""

_PRONTO = False


def garantir_tabelas(conn):
    global _PRONTO
    if _PRONTO:
        return
    with conn.cursor() as cur:
        cur.execute("SET lock_timeout = '5s'")
        cur.execute(DDL)
    conn.commit()
    _PRONTO = True


# ───────────────────────── datas ─────────────────────────

def mes_de(txt):
    """'2026-12' (ou date) → date(2026, 12, 1)."""
    if isinstance(txt, date):
        return txt.replace(day=1)
    try:
        a, m = str(txt).strip()[:7].split('-')
        return date(int(a), int(m), 1)
    except (ValueError, AttributeError):
        raise ValueError('Mês inválido (use AAAA-MM)')


def proximo_mes(m):
    return (m.replace(day=28) + timedelta(days=4)).replace(day=1)


def fim_do_mes(m):
    return proximo_mes(m) - timedelta(days=1)


def _data(v, campo):
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip()[:10])
    except (ValueError, TypeError):
        raise ValueError(f'{campo}: data inválida')


def _r2(v):
    return Decimal(v).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def _pct(v, campo='Taxa'):
    try:
        d = Decimal(str(v).replace(',', '.').replace('%', '').strip())
    except Exception:
        raise ValueError(f'{campo}: número inválido')
    if d < 0 or d > 100:
        raise ValueError(f'{campo}: entre 0 e 100%')
    return d


# ───────────────────────── regra (pura) ─────────────────────────

def vigente(versoes, dia):
    """versoes = [(desde, valor)] → valor com o maior desde ≤ dia (None se nenhum)."""
    melhor = None
    for desde, valor in versoes or ():
        if desde <= dia and (melhor is None or desde > melhor[0]):
            melhor = (desde, valor)
    return melhor[1] if melhor else None


def excecao_vigente(excecoes, codcli, codprod, dia):
    """Taxa do "sem participação" do cliente no dia: a do produto vence a do cliente todo."""
    prod = todo = None
    for e in excecoes.get(codcli, ()):
        if e['desde'] <= dia and (e['ate'] is None or dia <= e['ate']):
            if e['codprod'] is None:
                todo = e
            elif e['codprod'] == codprod:
                prod = e
    return prod or todo


def regra_linha(ln, ctx):
    """Taxa final de uma linha de venda. ln: dia, codepto, codcli, codprod, chave, preco (unitário).
    ctx: taxas {codepto: [(desde, pct)]}, excecoes {codcli: [...]}, limites {codprod: limite},
    decididas {(chave, codprod): '0'|'1/3'|'1/2'}, por_pedido {chave: '1/3'|'1/2'}."""
    taxa = vigente(ctx['taxas'].get(ln['codepto']), ln['dia'])
    lim = ctx['limites'].get(ln['codprod'])
    preco = ln.get('preco')
    abaixo = lim is not None and preco is not None and Decimal(preco) < Decimal(lim) - Decimal('0.005')
    red, origem = ctx['decididas'].get((ln['chave'], ln['codprod'])), 'decisao'
    if red is None and abaixo and ln['chave'] in ctx['por_pedido']:
        red, origem = ctx['por_pedido'][ln['chave']], 'pedido'
    if red is None:
        origem = None
    pct = (taxa or Decimal(0)) * (1 - REDUCOES[red or '0'])
    exc = excecao_vigente(ctx['excecoes'], ln['codcli'], ln['codprod'], ln['dia'])
    if exc is not None and Decimal(exc['pct']) < pct:
        pct = Decimal(exc['pct'])
    return {'taxa': taxa, 'abaixo': abaixo, 'limite': lim, 'reducao': red, 'reducao_origem': origem,
            'a_decidir': abaixo and red is None, 'excecao': exc, 'pct': pct.quantize(Decimal('0.0001'))}


def chave_nota(codfilial, numnota, numtransvenda):
    return f"{codfilial}:{int(numnota)}" if numnota else f"t{numtransvenda}"


# ───────────────────────── contexto (bancos) ─────────────────────────

def contexto(app):
    """Taxas, exceções, limites e decisões do banco do app."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codepto, desde, pct FROM comissao_taxa")
        taxas = defaultdict(list)
        for cd, desde, pct in cur.fetchall():
            taxas[cd].append((desde, Decimal(pct)))
        cur.execute("SELECT id, codcli, codprod, pct, desde, ate, motivo FROM comissao_excecao")
        excecoes = defaultdict(list)
        for i, cc, cp, pct, desde, ate, mot in cur.fetchall():
            excecoes[cc].append({'id': i, 'codcli': cc, 'codprod': cp, 'pct': Decimal(pct), 'desde': desde,
                                 'ate': ate, 'motivo': mot})
        cur.execute("SELECT codprod, col_extra FROM preco_tabela WHERE ativo AND col_extra IS NOT NULL AND col_extra > 0")
        limites = {cp: Decimal(v) for cp, v in cur.fetchall()}
        cur.execute("SELECT chave, codprod, reducao FROM comissao_reducao")
        decididas = {(ch, cp): r for ch, cp, r in cur.fetchall()}
        cur.execute("""SELECT id, empresa, nf, venda_direta, comissao_reducao FROM pedido
                       WHERE autorizacao = 'autorizada' AND comissao_reducao IS NOT NULL
                         AND status IN ('faturado', 'parcial')""")
        por_pedido = {}
        for pid, emp, nf, vd, red in cur.fetchall():
            if vd:
                por_pedido[f"t{900_000_000 + pid}"] = red
            for n in (nf or '').split(','):
                n = ''.join(ch for ch in n if ch.isdigit())
                if n:
                    por_pedido[f"{emp}:{int(n)}"] = red
    return {'taxas': dict(taxas), 'excecoes': dict(excecoes), 'limites': limites, 'decididas': decididas,
            'por_pedido': por_pedido}


def _tem_tabela(cur, nome):
    cur.execute("SELECT to_regclass(%s)", (nome,))
    return cur.fetchone()[0] is not None


def _vendas(cur, d0, d1):
    cur.execute("""SELECT numtransvenda, numnota, codfilial, dtsaida, codcli, cliente, codprod, descricao, codepto,
                          codusur, qt, vlvenda
                   FROM faturamento_vendas WHERE dtsaida BETWEEN %s AND %s AND coalesce(vlvenda, 0) <> 0""", (d0, d1))
    grupos = {}
    for nt, nn, fil, dia, cc, cli, cp, desc, dep, cu, qt, vl in cur.fetchall():
        ch = chave_nota(fil, nn, nt)
        g = grupos.get((ch, cp))
        if g is None:
            g = grupos[(ch, cp)] = {'tipo': 'venda', 'chave': ch, 'codprod': cp, 'codusur': cu, 'dia': dia,
                                    'numnota': nn or None, 'codfilial': fil, 'codcli': cc, 'cliente': cli,
                                    'produto': desc, 'codepto': dep, 'base': Decimal(0), 'qt': Decimal(0)}
        g['base'] += Decimal(vl)
        g['qt'] += Decimal(qt or 0)
    for g in grupos.values():
        g['preco'] = (g['base'] / g['qt']) if g['qt'] else None
    return list(grupos.values())


def _devolucoes(cur, d0, d1, ctx):
    """Linhas negativas de devolução/estorno no período + as que não entraram (com o motivo)."""
    if not _tem_tabela(cur, 'athenas_devolucao'):
        return [], []
    cur.execute("""SELECT d.empresa, d.idmaster, d.numero, d.data, d.tipo, d.nota_original, ac.codcli, ap.codprod,
                          d.qt, d.valor, coalesce(c.cliente, ac.nome), coalesce(p.descricao, ''), p.codepto
                   FROM athenas_devolucao d
                   LEFT JOIN athenas_cliente ac ON ac.empresa = d.empresa AND ac.codpessoa = d.codpessoa
                   LEFT JOIN athenas_produto ap ON ap.empresa = d.empresa AND ap.codproduto = d.codproduto
                   LEFT JOIN pcclient c ON c.codcli = ac.codcli
                   LEFT JOIN pcprodut p ON p.codprod = ap.codprod
                   WHERE d.data BETWEEN %s AND %s AND coalesce(d.valor, 0) <> 0""", (d0, d1))
    linhas, fora = [], []
    for emp, idm, num, dia, tipo, orig, cc, cp, qt, vl, cli, prod, dep_prod in cur.fetchall():
        base = {'tipo': tipo, 'chave': f"d{emp}:{idm}", 'codprod': cp, 'dia': dia, 'numnota': num,
                'codfilial': str(emp), 'codcli': cc, 'cliente': cli, 'produto': prod, 'base': -Decimal(vl),
                'nota_original': orig}
        if cc is None or cp is None:
            fora.append({**base, 'motivo': 'cliente ou produto sem vínculo no painel'})
            continue
        ref = None
        if orig:     # a venda original: mesma empresa, mesmo número, mesmo produto
            cur.execute("""SELECT numtransvenda, numnota, codfilial, dtsaida, codprod, codepto, codusur, qt, vlvenda
                           FROM faturamento_vendas WHERE codfilial = %s AND numnota = %s AND codprod = %s
                           ORDER BY vlvenda DESC LIMIT 1""", (str(emp), orig, cp))
            ref = cur.fetchone()
        if ref is None and tipo == 'estorno':
            fora.append({**base, 'motivo': 'a nota estornada não está nas vendas do painel'})
            continue
        if ref is None:   # devolução sem a nota original: a última venda do produto (senão de qualquer produto) ao cliente
            cur.execute("""SELECT numtransvenda, numnota, codfilial, dtsaida, codprod, codepto, codusur, qt, vlvenda
                           FROM faturamento_vendas WHERE codcli = %s AND dtsaida <= %s
                           ORDER BY (codprod = %s) DESC, dtsaida DESC LIMIT 1""", (cc, dia, cp))
            ref = cur.fetchone()
            if ref is None:
                fora.append({**base, 'motivo': 'cliente sem venda no painel (empresa do grupo ou sem histórico)'})
                continue
            achou = 'última venda ao cliente'
        else:
            achou = f'nota {ref[1]}'
        nt, nn, fil, rdia, rcp, dep, cu, rqt, rvl = ref
        mesmo = rcp == cp      # a venda achada é do mesmo produto: vale a taxa (e a redução) dela
        dep = dep if mesmo else dep_prod
        r = regra_linha({'dia': rdia, 'codepto': dep, 'codcli': cc, 'codprod': cp, 'chave': chave_nota(fil, nn, nt),
                         'preco': (Decimal(rvl) / Decimal(rqt)) if rqt and mesmo else None}, ctx)
        linhas.append({**base, 'codusur': cu, 'codepto': dep, 'regra': r, 'obs': f'venda original: {achou}'})
    return linhas, fora


def linhas_do_mes(ana, ctx, mes):
    """Linhas calculadas do mês com os dados de HOJE (venda + devolução/estorno) e as devoluções que ficaram de fora."""
    d0, d1 = mes, fim_do_mes(mes)
    with ana.cursor() as cur:
        vendas = _vendas(cur, d0, d1)
        devol, fora = _devolucoes(cur, d0, d1, ctx)
    out = []
    for ln in vendas:
        r = regra_linha(ln, ctx)
        out.append({**ln, 'regra': r, 'obs': None})
    out += devol
    for ln in out:
        r = ln.pop('regra')
        ln.update({'ref_mes': mes, 'taxa': r['taxa'], 'reducao': r['reducao'], 'reducao_origem': r['reducao_origem'],
                   'a_decidir': r['a_decidir'] and ln['tipo'] == 'venda', 'abaixo': r['abaixo'], 'limite': r['limite'],
                   'excecao': (r['excecao'] or {}).get('id'), 'excecao_pct': (r['excecao'] or {}).get('pct'),
                   'pct': r['pct'], 'comissao': _r2(ln['base'] * r['pct'] / 100)})
        if r['excecao'] is not None and r['pct'] == Decimal(r['excecao']['pct']):
            ln['obs'] = ((ln.get('obs') or '') + ' · sem participação').strip(' ·')
        if r['taxa'] is None:
            ln['obs'] = ((ln.get('obs') or '') + ' · categoria sem taxa').strip(' ·')
    return out, fora


# ───────────────────────── fechamento e ajustes ─────────────────────────

def meses_fechados(app):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT mes, fechado_em, usuario_nome, total FROM comissao_mes ORDER BY mes")
        return [{'mes': m, 'fechado_em': em, 'usuario_nome': u, 'total': t} for m, em, u, t in cur.fetchall()]


def primeiro_aberto(fechados):
    return proximo_mes(fechados[-1]['mes']) if fechados else None


def _ajustes(ana, app, ctx, fechados):
    """O que mudou nos meses fechados desde o fechamento: (atual − já lançado) por nota+produto+tipo, no vendedor
    que recebeu (ou no da venda, se a nota é nova)."""
    out = []
    with app.cursor() as cur:
        for f in fechados:
            m = f['mes']
            cur.execute("""SELECT tipo, chave, codprod, sum(comissao), sum(base),
                                  (array_agg(codusur ORDER BY abs(comissao) DESC))[1],
                                  (array_agg(row_to_json(l)::text ORDER BY (mes = ref_mes) DESC))[1]
                           FROM comissao_linha l WHERE ref_mes = %s GROUP BY tipo, chave, codprod""", (m,))
            lancado = {(t, ch, cp): (Decimal(c or 0), Decimal(b or 0), cu, j) for t, ch, cp, c, b, cu, j in cur.fetchall()}
            atuais, _ = linhas_do_mes(ana, ctx, m)
            agora = {}
            for ln in atuais:
                agora[(ln['tipo'], ln['chave'], ln['codprod'])] = ln
            for k in set(lancado) | set(agora):
                c_l, b_l, cu_l, _j = lancado.get(k, (Decimal(0), Decimal(0), None, None))
                ln = agora.get(k)
                c_a = ln['comissao'] if ln else Decimal(0)
                b_a = ln['base'] if ln else Decimal(0)
                if c_a == c_l and b_a == b_l:
                    continue
                if ln is None:
                    ln = json.loads(_j)
                    ln['dia'] = date.fromisoformat(ln['dia']) if ln.get('dia') else None
                    obs = 'saiu da base depois do fechamento (nota cancelada ou estornada)'
                elif k not in lancado:
                    obs = 'entrou depois do fechamento'
                else:
                    obs = 'mudou depois do fechamento'
                out.append({**{x: ln.get(x) for x in ('tipo', 'chave', 'codprod', 'dia', 'numnota', 'codfilial',
                                                      'codcli', 'cliente', 'produto', 'codepto')},
                            'ref_mes': m, 'codusur': cu_l if cu_l is not None else ln.get('codusur'),
                            'base': b_a - b_l, 'taxa': None, 'reducao': None, 'pct': None, 'comissao': c_a - c_l,
                            'obs': f'ajuste de {m:%m/%Y}: {obs}', 'a_decidir': False})
    return out


def calcular(ana, app, mes):
    """O mês: fechado → a foto; aberto → as linhas de hoje (+ os ajustes, se for o primeiro mês aberto)."""
    mes = mes_de(mes)
    fechados = meses_fechados(app)
    fech = next((f for f in fechados if f['mes'] == mes), None)
    if fech:
        with app.cursor() as cur:
            cur.execute("""SELECT tipo, chave, codprod, codusur, dia, numnota, codfilial, codcli, cliente, produto,
                                  codepto, base, taxa, reducao, pct, comissao, obs, ref_mes
                           FROM comissao_linha WHERE mes = %s""", (mes,))
            cols = [c[0] for c in cur.description]
            linhas = [dict(zip(cols, r)) for r in cur.fetchall()]
        return {'mes': mes, 'fechado': fech, 'linhas': linhas, 'fora': [], 'fechados': fechados}
    ctx = contexto(app)
    linhas, fora = linhas_do_mes(ana, ctx, mes)
    pa = primeiro_aberto(fechados)
    if pa is not None and mes == pa:
        linhas += _ajustes(ana, app, ctx, fechados)
    return {'mes': mes, 'fechado': None, 'linhas': linhas, 'fora': fora, 'fechados': fechados}


def resumo(res, vendedores=None, codusur=None):
    """Totais do mês e por vendedor. `codusur` = só as linhas desse vendedor (visão do vendedor)."""
    vendedores = vendedores or {}
    linhas = [l for l in res['linhas'] if codusur is None or l.get('codusur') == codusur]
    por = {}
    for l in linhas:
        cu = l.get('codusur')
        v = por.setdefault(cu, {'codusur': cu, 'nome': vendedores.get(cu) or (f'Vendedor {cu}' if cu else 'Sem vendedor'),
                                'base': Decimal(0), 'vendas': Decimal(0), 'devolucoes': Decimal(0),
                                'ajustes': Decimal(0), 'total': Decimal(0), 'a_decidir': 0})
        c = Decimal(l.get('comissao') or 0)
        if l['ref_mes'] != res['mes']:
            v['ajustes'] += c
        elif l['tipo'] == 'venda':
            v['vendas'] += c
            v['base'] += Decimal(l.get('base') or 0)
        else:
            v['devolucoes'] += c
            v['base'] += Decimal(l.get('base') or 0)
        v['total'] += c
        v['a_decidir'] += 1 if l.get('a_decidir') else 0
    lista = sorted(por.values(), key=lambda v: -v['total'])
    for v in lista:
        v['pct_efetivo'] = (v['total'] / v['base'] * 100).quantize(Decimal('0.01')) if v['base'] else None
    tot = {k: sum((v[k] for v in lista), Decimal(0)) for k in ('base', 'vendas', 'devolucoes', 'ajustes', 'total')}
    tot['a_decidir'] = sum(v['a_decidir'] for v in lista)
    tot['pct_efetivo'] = (tot['total'] / tot['base'] * 100).quantize(Decimal('0.01')) if tot['base'] else None
    tot['sem_taxa'] = sum(1 for l in linhas if l['tipo'] == 'venda' and l['ref_mes'] == res['mes']
                          and l.get('taxa') is None and not res['fechado'])
    return {'totais': tot, 'vendedores': lista, 'linhas': linhas}


def fechar(ana, app, mes, usuario):
    mes = mes_de(mes)
    if fim_do_mes(mes) >= date.today():
        raise ValueError('Só dá para fechar um mês que já terminou')
    res = calcular(ana, app, mes)
    if res['fechado']:
        raise ValueError(f'{mes:%m/%Y} já está fechado')
    pa = primeiro_aberto(res['fechados'])
    if pa is not None and mes != pa:
        raise ValueError(f'Feche os meses em ordem: o próximo é {pa:%m/%Y}')
    pend = sum(1 for l in res['linhas'] if l.get('a_decidir'))
    if pend:
        raise ValueError(f'Há {pend} item(ns) abaixo do limite sem decisão da redução: decida antes de fechar')
    total = sum((Decimal(l['comissao'] or 0) for l in res['linhas']), Decimal(0))
    with app.cursor() as cur:
        cur.execute("INSERT INTO comissao_mes (mes, usuario_id, usuario_nome, total) VALUES (%s,%s,%s,%s)",
                    (mes, usuario.get('id'), usuario.get('nome'), total))
        cur.executemany("""INSERT INTO comissao_linha (mes, ref_mes, tipo, chave, codprod, codusur, dia, numnota, codfilial,
                           codcli, cliente, produto, codepto, base, taxa, reducao, pct, comissao, obs)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        [(mes, l['ref_mes'], l['tipo'], l['chave'], l.get('codprod'), l.get('codusur'), l.get('dia'),
                          l.get('numnota'), l.get('codfilial'), l.get('codcli'), l.get('cliente'), l.get('produto'),
                          l.get('codepto'), l.get('base'), l.get('taxa'), l.get('reducao'), l.get('pct'),
                          l.get('comissao'), l.get('obs')) for l in res['linhas']])
        _registrar(cur, usuario, 'mes', mes.isoformat(), f'Comissão {mes:%m/%Y}', 'fechamento', None,
                   f'fechado · total {total:.2f}')
    app.commit()
    return total


def reabrir(app, mes, usuario, motivo=None):
    mes = mes_de(mes)
    fechados = meses_fechados(app)
    if not fechados or fechados[-1]['mes'] != mes:
        raise ValueError('Só dá para reabrir o último mês fechado')
    with app.cursor() as cur:
        cur.execute("DELETE FROM comissao_linha WHERE mes = %s", (mes,))
        cur.execute("DELETE FROM comissao_mes WHERE mes = %s", (mes,))
        _registrar(cur, usuario, 'mes', mes.isoformat(), f'Comissão {mes:%m/%Y}', 'fechamento',
                   f'fechado · total {fechados[-1]["total"]:.2f}', 'reaberto', motivo)
    app.commit()


# ───────────────────────── cadastros (taxa, sem participação, decisão) ─────────────────────────

def _registrar(cur, usuario, sub, chave, descricao, campo, antes, depois, motivo=None):
    import comercial_admin
    comercial_admin.registrar(cur, usuario, 'comissao', f'{sub}:{chave}', descricao, campo, antes, depois, motivo)


def _limite_datas(app):
    """Primeiro dia que ainda pode mudar (o mês seguinte ao último fechado) — None se nunca fechou."""
    return primeiro_aberto(meses_fechados(app))


def listar_taxas(app, deptos):
    """deptos = {codepto: nome}. Uma linha por categoria: a taxa de hoje + o histórico."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT id, codepto, pct, desde, usuario_nome, motivo, em FROM comissao_taxa ORDER BY desde DESC, id DESC")
        hist = defaultdict(list)
        for i, cd, pct, desde, u, mot, em in cur.fetchall():
            hist[cd].append({'id': i, 'pct': pct, 'desde': desde, 'usuario_nome': u, 'motivo': mot, 'em': em})
    hoje = date.today()
    out = []
    for cd in sorted(set(deptos) | set(hist), key=lambda c: (deptos.get(c) or '').upper()):
        h = hist.get(cd, [])
        atual = vigente([(x['desde'], x) for x in h], hoje)
        out.append({'codepto': cd, 'nome': deptos.get(cd) or f'Divisão {cd}', 'pct': atual['pct'] if atual else None,
                    'desde': atual['desde'] if atual else None, 'futura': next((x for x in h if x['desde'] > hoje), None),
                    'historico': h})
    return out


def salvar_taxa(app, codepto, pct, desde, usuario, motivo=None, nome=None):
    garantir_tabelas(app)
    pct, desde = _pct(pct), _data(desde, 'Vale a partir de')
    lim = _limite_datas(app)
    if lim and desde < lim:
        raise ValueError(f'O mês até {lim - timedelta(days=1):%m/%Y} está fechado: a taxa nova vale a partir de {lim:%d/%m/%Y}')
    with app.cursor() as cur:
        cur.execute("SELECT pct FROM comissao_taxa WHERE codepto = %s AND desde <= %s ORDER BY desde DESC LIMIT 1",
                    (int(codepto), desde))
        r = cur.fetchone()
        cur.execute("""INSERT INTO comissao_taxa (codepto, pct, desde, usuario_id, usuario_nome, motivo)
                       VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (codepto, desde) DO UPDATE SET pct = EXCLUDED.pct,
                       usuario_id = EXCLUDED.usuario_id, usuario_nome = EXCLUDED.usuario_nome, motivo = EXCLUDED.motivo,
                       em = NOW()""", (int(codepto), pct, desde, usuario.get('id'), usuario.get('nome'), motivo))
        _registrar(cur, usuario, 'taxa', codepto, nome or f'Divisão {codepto}', f'Taxa a partir de {desde:%d/%m/%Y}',
                   f'{r[0]}%' if r else None, f'{pct}%', motivo)
    app.commit()


def excluir_taxa(app, tid, usuario, motivo=None, nome=None):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT codepto, pct, desde FROM comissao_taxa WHERE id = %s", (tid,))
        r = cur.fetchone()
        if not r:
            raise LookupError('Taxa não encontrada')
        lim = _limite_datas(app)
        if lim and r[2] < lim:
            raise ValueError('Esta taxa já valeu num mês fechado: para mudar, lance uma taxa nova a partir do mês aberto')
        cur.execute("DELETE FROM comissao_taxa WHERE id = %s", (tid,))
        _registrar(cur, usuario, 'taxa', r[0], nome or f'Divisão {r[0]}', f'Taxa a partir de {r[2]:%d/%m/%Y}',
                   f'{r[1]}%', 'excluída', motivo)
    app.commit()


def listar_excecoes(app):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("""SELECT id, codcli, cliente_nome, codprod, produto_nome, pct, desde, ate, motivo, usuario_nome, em
                       FROM comissao_excecao ORDER BY (ate IS NULL OR ate >= CURRENT_DATE) DESC, cliente_nome, produto_nome""")
        cols = [c[0] for c in cur.description]
        out = [dict(zip(cols, r)) for r in cur.fetchall()]
    hoje = date.today()
    for e in out:
        e['vigente'] = e['desde'] <= hoje and (e['ate'] is None or hoje <= e['ate'])
    return out


def salvar_excecao(app, dados, usuario):
    garantir_tabelas(app)
    try:
        codcli = int(dados.get('codcli'))
    except (TypeError, ValueError):
        raise ValueError('Escolha o cliente')
    cp = dados.get('codprod')
    codprod = int(cp) if cp not in (None, '', 'todos') else None
    pct = _pct(dados.get('pct'), 'Taxa sem participação')
    desde = _data(dados.get('desde') or date.today().replace(day=1), 'Vale a partir de')
    ate = _data(dados['ate'], 'Até') if dados.get('ate') else None
    if ate and ate < desde:
        raise ValueError('"Até" antes do início')
    lim = _limite_datas(app)
    if lim and desde < lim:
        raise ValueError(f'O mês até {lim - timedelta(days=1):%m/%Y} está fechado: vale a partir de {lim:%d/%m/%Y}')
    motivo = (dados.get('motivo') or '').strip()[:300] or None
    with app.cursor() as cur:
        cur.execute("""INSERT INTO comissao_excecao (codcli, codprod, pct, desde, ate, motivo, cliente_nome, produto_nome,
                       usuario_id, usuario_nome) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (codcli, codprod, pct, desde, ate, motivo, dados.get('cliente_nome'),
                     dados.get('produto_nome') if codprod else None, usuario.get('id'), usuario.get('nome')))
        eid = cur.fetchone()[0]
        alvo = f"{dados.get('cliente_nome') or codcli} · {dados.get('produto_nome') or codprod or 'todos os produtos'}"
        _registrar(cur, usuario, 'excecao', eid, alvo, 'Sem participação', None,
                   f"{pct}% de {desde:%d/%m/%Y}" + (f" até {ate:%d/%m/%Y}" if ate else ''), motivo)
    app.commit()
    return eid


def encerrar_excecao(app, eid, ate, usuario, motivo=None):
    """Encerra (põe o fim) ou exclui (se ainda não valeu em mês fechado e o fim é antes do início)."""
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT desde, ate, pct, cliente_nome, produto_nome FROM comissao_excecao WHERE id = %s", (eid,))
        r = cur.fetchone()
        if not r:
            raise LookupError('Regra não encontrada')
        desde, ate_antes, pct, cli, prod = r
        lim = _limite_datas(app)
        alvo = f"{cli} · {prod or 'todos os produtos'}"
        if ate is None:      # excluir
            if lim and desde < lim:
                raise ValueError('Esta regra já valeu num mês fechado: encerre com uma data de fim')
            cur.execute("DELETE FROM comissao_excecao WHERE id = %s", (eid,))
            _registrar(cur, usuario, 'excecao', eid, alvo, 'Sem participação', f'{pct}%', 'excluída', motivo)
        else:
            ate = _data(ate, 'Até')
            if ate < desde:
                raise ValueError('O fim fica antes do início: exclua a regra')
            if lim and ate < lim - timedelta(days=1):
                raise ValueError(f'O mês até {lim - timedelta(days=1):%m/%Y} está fechado: o fim é a partir de '
                                 f'{lim - timedelta(days=1):%d/%m/%Y}')
            cur.execute("UPDATE comissao_excecao SET ate = %s WHERE id = %s", (ate, eid))
            _registrar(cur, usuario, 'excecao', eid, alvo, 'Sem participação: fim',
                       f'{ate_antes:%d/%m/%Y}' if ate_antes else 'sem fim', f'{ate:%d/%m/%Y}', motivo)
    app.commit()


def decidir_reducao(app, mes, chave, codprod, reducao, usuario, descricao=None):
    """Administrador/supervisor decide a redução de um item (nota + produto) de um mês ABERTO.
    reducao '0' = sem redução; None/'' = apaga a decisão (volta ao que o pedido diz, ou "a decidir")."""
    garantir_tabelas(app)
    mes = mes_de(mes)
    if any(f['mes'] == mes for f in meses_fechados(app)):
        raise ValueError(f'{mes:%m/%Y} está fechado')
    if reducao not in (None, '') and reducao not in REDUCOES:
        raise ValueError('Redução inválida (sem redução, 1/3 ou 1/2)')
    with app.cursor() as cur:
        cur.execute("SELECT reducao FROM comissao_reducao WHERE chave = %s AND codprod = %s", (chave, int(codprod)))
        r = cur.fetchone()
        if reducao in (None, ''):
            cur.execute("DELETE FROM comissao_reducao WHERE chave = %s AND codprod = %s", (chave, int(codprod)))
        else:
            cur.execute("""INSERT INTO comissao_reducao (chave, codprod, reducao, usuario_id, usuario_nome)
                           VALUES (%s,%s,%s,%s,%s) ON CONFLICT (chave, codprod) DO UPDATE SET reducao = EXCLUDED.reducao,
                           usuario_id = EXCLUDED.usuario_id, usuario_nome = EXCLUDED.usuario_nome, em = NOW()""",
                        (chave, int(codprod), reducao, usuario.get('id'), usuario.get('nome')))
        _registrar(cur, usuario, 'reducao', f'{chave}:{codprod}', descricao or f'Nota {chave} · produto {codprod}',
                   'Redução da comissão (abaixo do limite)', ROTULO_REDUCAO.get(r[0]) if r else None,
                   ROTULO_REDUCAO.get(reducao) if reducao else 'sem decisão')
    app.commit()


def config(app):
    garantir_tabelas(app)
    with app.cursor() as cur:
        cur.execute("SELECT chave, valor FROM comissao_config")
        d = dict(cur.fetchall())
    return {'vendedor_ve': d.get('vendedor_ve') == '1'}


def salvar_config(app, vendedor_ve, usuario):
    garantir_tabelas(app)
    antes = config(app)['vendedor_ve']
    with app.cursor() as cur:
        cur.execute("""INSERT INTO comissao_config (chave, valor, usuario_nome) VALUES ('vendedor_ve', %s, %s)
                       ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor, usuario_nome = EXCLUDED.usuario_nome,
                       em = NOW()""", ('1' if vendedor_ve else '0', usuario.get('nome')))
        _registrar(cur, usuario, 'config', 'vendedor_ve', 'Comissão', 'Vendedor vê a própria comissão',
                   'sim' if antes else 'não', 'sim' if vendedor_ve else 'não')
    app.commit()
