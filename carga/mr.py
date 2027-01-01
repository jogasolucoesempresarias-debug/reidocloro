"""Carga do ERP MR Sistemas (Firebird 4) no banco analítico — a mesma plataforma, outro ERP.

Lê o banco do cliente pela rede, com usuário próprio de LEITURA e sempre em transação somente leitura (a mesma
leitura de carga/athenas.py), e grava as mesmas tabelas `athenas_*` (o nome é histórico: são as "tabelas do ERP").
Daí em diante tudo é igual: venda das análises, fila do faturamento, nota ligada ao pedido, cadastro.

    python -I -X utf8 carga/mr.py exportar-direto <host/porta:banco> <empresa> <pasta> [desde AAAA-MM-DD]
    python -I -X utf8 carga/mr.py carregar <pasta> <regras.json> [--aplicar] [--recalcular-donos] [--forcar]
    python -I -X utf8 carga/mr.py conferir       # leitura sem novidade (igual à do athenas.py)

Diferenças para o Athenas:
- Não existe planilha: vendedores, clientes, produtos e divisões saem do ERP. O código do ERP É o código do app.
- VENDA = nota dos tipos `tipos_venda` com PDV na situação 3. Situação 0 = a nota foi cancelada ou estornada e a venda
  continua no ERP: fica como cancelada, a não ser que as regras digam `"situacao_0_e_venda": true`.
- O ERP grava quem vendeu: a venda é do vendedor da NOTA (régua "linha"). O DONO da carteira é quem mais vendeu para o
  cliente nos últimos 12 meses da base; sem venda nesse período, o último que vendeu; sem venda nenhuma, o do cadastro.
  O dono é calculado uma vez e depois só muda na plataforma (Cadastros) — `--recalcular-donos` refaz.
- Produto: entra o que já foi vendido na janela (o cadastro mistura rótulo, frasco, veículo…).

Regras (arquivo FORA do repositório), por exemplo:
    {"empresas": {"1": {"nome": "Empresa"}}, "desde": "2024-01-01", "tipos_venda": [1, 4, 11],
     "situacao_0_e_venda": false, "vendedor_padrao": 1, "vendedores_inativos": [4],
     "divisoes": [["AGUA SANITARIA", "Água sanitária"], ["", "Outros"]]}
`divisoes`: começo do nome do produto (sem acento) → divisão; a primeira que bater vale.
"""
import json
import os
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))          # -I tira a pasta do script do caminho
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import athenas as base  # noqa: E402

BLOCOS = ('notas', 'itens', 'clientes', 'produtos', 'vendedores')
DESDE = '2024-01-01'
RESERVA_CLIENTE = 1_000_000    # cliente criado na plataforma ganha código acima disto: nunca colide com o do ERP
RESERVA_VENDEDOR = 1_000
RESERVA_PRODUTO = 100_000
SUPERVISOR = 1


# ───────────────────────────── leitura ─────────────────────────────

def sql_direto(desde=DESDE, tipos=(1, 4, 11)):
    """As consultas numa transação só, SOMENTE LEITURA e SNAPSHOT, uma linha por registro separada por '|'."""
    date.fromisoformat(desde)
    tp = ', '.join(str(int(t)) for t in tipos)
    nota = "N.EMPRESACODIGO = {0}.EMPRESACODIGO AND N.NFNUMERO = {0}.NFNUMERO AND N.NFDATAEMISSAO = {0}.NFDATAEMISSAO " \
           "AND N.NFSERIE = {0}.NFSERIE"
    # o filtro de tipo é obrigatório: em bonificação e remessa o NFPEDIDOCOD é de outra numeração e coincide com venda antiga
    filtro = f"N.NFDATAEMISSAO >= '{desde}' AND N.NFTIPO = 1 AND N.TIPOORCACODIGO IN ({tp})"
    chave = "TRIM(N.NFSERIE) || '-' || N.NFNUMERO"
    de_notas = (f"FROM NF N JOIN NFPEDIDO K ON {nota.format('K')} JOIN PDV P ON P.PDVCODIGO = K.NFPEDIDOCOD")
    sqls = {
        'notas': (["N.EMPRESACODIGO", chave, "N.NFNUMERO", "N.NFDATAEMISSAO", "N.TIPOORCACODIGO", "T.TIPOORCANOME",
                   "N.NFVALORNOTA", "P.PDVSITUACAO", "N.NFCANCEL", "N.CLIENTECODIGO", "P.VENDEDORCODIGO"],
                  f"{de_notas} LEFT JOIN TIPOORCA T ON T.TIPOORCACODIGO = N.TIPOORCACODIGO WHERE {filtro}"),
        # valor do item sem ICMS-ST (o ST fica só no total da nota)
        'itens': (["N.EMPRESACODIGO", chave, "I.PRODUTOCODIGO", "I.NFITEMQUANT",
                   "I.NFITEMVALTOTAL - COALESCE(I.NFITEMDESCTOT, 0)", "I.NFITEMVALUNIT"],
                  f"FROM NFITEM I JOIN NF N ON {nota.format('I')} WHERE {filtro}"),
        'clientes': (["C.CLIENTECODIGO", "C.CLIENTECPF", "C.CLIENTENOME", "C.CLIENTEFANTASIA",
                      "TRIM(COALESCE(E.CLIENTEENDRUA, '')) || IIF(TRIM(COALESCE(E.CLIENTEENDNUM, '')) = '', '', "
                      "', ' || TRIM(E.CLIENTEENDNUM)) || IIF(TRIM(COALESCE(E.CLIENTEENDCOMP, '')) = '', '', "
                      "' - ' || TRIM(E.CLIENTEENDCOMP))",
                      "E.CLIENTEENDBAIRRO", "D.CIDADENOME", "E.ESTADOCODIGO", "E.CLIENTEENDCEP", "T.CLIENTECONTATOTEL",
                      "T.CLIENTECONTATOEMAIL", "T.CLIENTECONTATONOME", "C.CLIENTEATIVO", "C.CLIENTEDATACADASTRO",
                      "C.VENDEDORCODIGO"],
                     "FROM CLIENTE C "
                     "LEFT JOIN CLIENTEEND E ON E.CLIENTECODIGO = C.CLIENTECODIGO AND E.CLIENTEENDITEM = "
                     "(SELECT MIN(X.CLIENTEENDITEM) FROM CLIENTEEND X WHERE X.CLIENTECODIGO = C.CLIENTECODIGO) "
                     "LEFT JOIN CIDADE D ON D.CIDADECODIGO = E.CIDADECODIGO "
                     "LEFT JOIN CLIENTECONTATO T ON T.CLIENTECODIGO = C.CLIENTECODIGO AND T.CLIENTECONTATOITEM = "
                     "(SELECT MIN(X.CLIENTECONTATOITEM) FROM CLIENTECONTATO X WHERE X.CLIENTECODIGO = C.CLIENTECODIGO)"),
        'produtos': (["P.PRODUTOCODIGO", "P.PRODUTONOME", "U.UNIDADESIGLA", "P.PRODUTONCM", "P.PRODUTOINATIVO", "P.PRODUTOPESOLIQ"],
                     "FROM PRODUTO P LEFT JOIN UNIDADE U ON U.UNIDADECODIGO = P.UNIDADECODIGO"),
        'vendedores': (["V.VENDEDORCODIGO", "V.VENDEDORNOME", "V.VENDEDORDESATIVADO"], "FROM VENDEDOR V"),
        'compras': (["E.EMPRESACODIGO", "E.ENTRADACONTROLE", "E.ENTRADANDOC", "E.ENTRADADATAENT", "E.FORNECEDORCODIGO",
                     "COALESCE(NULLIF(TRIM(F.FORNECEDORFANTASIA), ''), F.FORNECEDORNOME)", "I.PRODUTOCODIGO",
                     "COALESCE(NULLIF(I.ENTRADAITEMQUANTCONV, 0), I.ENTRADAITEMQUANT)", "I.ENTRADAITEMCONTABIL"],
                    "FROM ENTRADA E JOIN ENTRADAITEM I ON I.ENTRADACONTROLE = E.ENTRADACONTROLE "
                    "LEFT JOIN FORNECEDOR F ON F.FORNECEDORCODIGO = E.FORNECEDORCODIGO "
                    f"WHERE E.ENTRADADATAENT >= '{desde}'"),
        'notas_extra': (["N.EMPRESACODIGO", chave,
                         "(SELECT LIST(DISTINCT G.CONDPAGNOME, ', ') FROM PDVFORMAPAG X JOIN CONDPAG G ON "
                         "G.CONDPAGCODIGO = X.CONDPAGCODIGO WHERE X.PDVCODIGO = P.PDVCODIGO)",
                         "(SELECT LIST(CAST(X.PDVFORMAPAGVENCIMENTO AS VARCHAR(10)), ',') FROM PDVFORMAPAG X "
                         "WHERE X.PDVCODIGO = P.PDVCODIGO)", "B.TIPOCOBNOME"],
                        f"{de_notas} LEFT JOIN TIPOCOB B ON B.TIPOCOBCODIGO = P.TIPOCOBCODIGO WHERE {filtro}"),
    }
    partes = ['SET BAIL ON;', 'SET HEADING OFF;', 'COMMIT;', 'SET TRANSACTION READ ONLY ISOLATION LEVEL SNAPSHOT;']
    for nome, (campos, resto) in sqls.items():
        partes += [f"SELECT '#{nome}' FROM RDB$DATABASE;", f"SELECT {base._linha(campos)} {resto};"]
    return '\n'.join(partes + ["SELECT '#fim' FROM RDB$DATABASE;", 'COMMIT;', ''])


def _int(v):
    return int(v) if str(v).strip().lstrip('-').isdigit() else None


def _fone(v):
    """Telefone de verdade: pelo menos 8 dígitos, não todos iguais (o cadastro tem '0', '-', '00000000')."""
    d = base._so_digitos(v)
    return v if len(d) >= 8 and len(set(d)) > 1 else ''


def _email(v):
    """Só o endereço (há cadastro com 'undefined [fulano@x.com' e com vários juntos: fica o primeiro)."""
    m = re.search(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+', v)
    return m[0].lower() if m else ''


def ler(pasta, regras):
    """Os arquivos do exportar-direto → as mesmas estruturas do athenas.py + os vendedores e o vendedor do cadastro."""
    notas, itens, clientes, produtos, vendedores = [], [], {}, {}, {}
    conta_0 = bool(regras.get('situacao_0_e_venda'))
    for emp_s in regras['empresas']:
        emp = int(emp_s)
        vistas = set()
        for e, chave, num, dt, tp, tnome, val, sit, canc, cli, vend in base._ler(pasta, 'notas', emp, 11):
            if _int(e) != emp:
                continue
            if chave in vistas:
                raise SystemExit(f'nota {chave} ligada a mais de uma venda — a leitura mudou, nada gravado')
            vistas.add(chave)
            valida = (sit == '3' and canc == '0') or (conta_0 and sit == '0')
            notas.append({'empresa': emp, 'idmaster': chave, 'numero': _int(num), 'nfse': False, 'data': base._data(dt),
                          'tm': _int(tp), 'tipo': tnome, 'venda': True, 'cancelada': not valida, 'situacao': sit,
                          'valor': base._dec(val), 'codpessoa': cli, 'filial': str(emp), 'codusur': _int(vend)})
        for e, chave, prod, qt, val, unit in base._ler(pasta, 'itens', emp, 6):
            if _int(e) == emp:
                itens.append({'empresa': emp, 'idmaster': chave, 'codproduto': prod, 'qt': base._dec(qt),
                              'valor': base._dec(val), 'preco': base._dec(unit)})
        for r in base._ler(pasta, 'clientes', emp, 15):
            cod, doc, nome, fant, end, bairro, cid, uf, cep, fone, email, cont, ativo, dcad, vend = r
            clientes[(emp, cod)] = {'empresa': emp, 'codpessoa': cod, 'cnpj': base._so_digitos(doc), 'nome': nome,
                                    'fantasia': fant, 'endereco': end, 'bairro': bairro, 'cidade': cid, 'uf': uf[:2],
                                    'cep': base._so_digitos(cep), 'telefone': _fone(fone), 'celular': '',
                                    'email': _email(email), 'contato': cont, 'situacao': ativo,
                                    'cadastro': base._data(dcad), 'vendedor': _int(vend)}
        for cod, nome, un, ncm, inativo, peso in base._ler(pasta, 'produtos', emp, 6):
            produtos[(emp, cod)] = {'empresa': emp, 'codproduto': cod, 'nome': nome, 'unidade': un, 'ncm': ncm,
                                    'ativo': inativo != '1', 'grupo': '', 'peso': base._dec(peso)}
        for cod, nome, desativado in base._ler(pasta, 'vendedores', emp, 3):
            vendedores[int(cod)] = {'nome': nome.title(), 'ativo': not desativado}
    for cod in regras.get('vendedores_inativos', []):
        if cod in vendedores:
            vendedores[cod]['ativo'] = False
    return notas, itens, clientes, produtos, vendedores


def ler_compras(pasta, regras):
    out = []
    for emp in map(int, regras['empresas']):
        for e, idm, num, dt, forn, fnome, prod, qt, val in base._ler(pasta, 'compras', emp, 9):
            if _int(e) == emp and base._dec(qt) > 0 and base._dec(val) > 0:
                out.append({'empresa': emp, 'idmaster': idm, 'numero': _int(num), 'data': base._data(dt), 'tipo_nome': 'Compra',
                            'codpessoa': forn, 'fornecedor': fnome, 'codproduto': prod, 'qt': base._dec(qt),
                            'valor': base._dec(val)})
    return out


def ler_notas_extra(pasta, regras):
    return [{'empresa': emp, 'idmaster': chave, 'romaneio': None, 'prazo': prazo or None, 'obs': None,
             'vencimentos': ','.join(sorted({v for v in venc.split(',') if v})) or None, 'modalidade': modal or None}
            for emp in map(int, regras['empresas'])
            for e, chave, prazo, venc, modal in base._ler(pasta, 'notas_extra', emp, 5) if _int(e) == emp]


# ───────────────────────────── regras puras ─────────────────────────────

def _sem_acento(s):
    return ' '.join(unicodedata.normalize('NFKD', str(s or '')).encode('ascii', 'ignore').decode().upper().split())


def divisao_do_produto(nome, divisoes):
    alvo = _sem_acento(nome)
    return next((d for comeco, d in divisoes if alvo.startswith(_sem_acento(comeco))), 'Outros')


def donos(notas, clientes, vendedores, padrao=None):
    """{código do cliente no ERP: vendedor dono}. Quem mais vendeu (nº de notas; empate = valor) nos 12 meses até a última
    venda da base; senão o último que vendeu; senão o do cadastro; senão `padrao`."""
    validas = [n for n in notas if n['venda'] and not n['cancelada'] and n['data'] and n['codusur'] in vendedores]
    corte = max((n['data'] for n in validas), default=date.today()) - timedelta(days=365)
    ano, ultimo = defaultdict(lambda: defaultdict(lambda: [0, 0])), {}
    for n in sorted(validas, key=lambda x: (x['data'], x['numero'] or 0)):
        ultimo[n['codpessoa']] = n['codusur']
        if n['data'] > corte:
            c = ano[n['codpessoa']][n['codusur']]
            c[0] += 1
            c[1] += n['valor']
    out = {}
    for c in clientes.values():
        cod = c['codpessoa']
        if cod in ano:
            out[cod] = max(ano[cod], key=lambda v: (*ano[cod][v], -v))
        else:
            out[cod] = ultimo.get(cod) or (c['vendedor'] if c['vendedor'] in vendedores else None) or padrao
    return out


def nome_cliente(c):
    return ' '.join((c['fantasia'] or c['nome'] or f"Cliente {c['codpessoa']}").split()).title()


# ───────────────────────────── gravação ─────────────────────────────

def _preparar_base(cur, regras):
    """Base nova: tabelas, calendário, empresa, time e as faixas de código da plataforma."""
    cur.execute("SET lock_timeout = '10s'")
    cur.execute("SELECT to_regclass('faturamento_vendas')")
    if not cur.fetchone()[0]:
        cur.execute((base.APP / '_seed_demo' / 'schema.sql').read_text(encoding='utf-8'))
    cur.execute("""CREATE TABLE IF NOT EXISTS pcdepto (codepto INTEGER PRIMARY KEY, descricao TEXT);
                   CREATE TABLE IF NOT EXISTS pcsecao (codsec INTEGER PRIMARY KEY, descricao TEXT);
                   CREATE TABLE IF NOT EXISTS empresa (codfilial CHAR(1) PRIMARY KEY, nome TEXT)""")
    cur.execute(base.DDL)
    cur.execute(base.DDL_VENDAS)
    cur.executemany("INSERT INTO empresa VALUES (%s,%s) ON CONFLICT (codfilial) DO UPDATE SET nome = EXCLUDED.nome",
                    [(k, v['nome']) for k, v in regras['empresas'].items()])
    cur.execute("INSERT INTO pcsuperv VALUES (%s,%s,NULL) ON CONFLICT (codsupervisor) DO NOTHING",
                (SUPERVISOR, regras.get('time_padrao', 'Comercial')))
    cur.execute("""INSERT INTO calendario SELECT d::date, to_char(d, 'YYYYMM')::int, extract(year FROM d)::int,
                          extract(month FROM d)::int, CASE WHEN extract(isodow FROM d) < 6 THEN 'S' ELSE 'N' END
                   FROM generate_series(%s::date, date_trunc('year', now()) + interval '3 years' - interval '1 day', '1 day') d
                   ON CONFLICT (data) DO NOTHING""", (regras.get('desde', DESDE)[:4] + '-01-01',))
    cur.executemany("INSERT INTO codigo_map VALUES (%s, 'reserva:plataforma', %s) ON CONFLICT DO NOTHING",
                    [('cliente', RESERVA_CLIENTE), ('vendedor', RESERVA_VENDEDOR), ('produto', RESERVA_PRODUTO)])
    # quem vendeu é o da nota (o ERP grava): trocar o dono na plataforma não reescreve a venda passada
    cur.execute("INSERT INTO carga_parametro VALUES ('regua_vendedor', 'linha') "
                "ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor")


def _cadastros(cur, notas, itens, clientes, produtos, vendedores, regras, trocas, recalcular):
    """Vendedores, clientes, divisões e produtos do ERP nas tabelas das análises. Preenche codcli/codprod."""
    cur.executemany("""INSERT INTO pcusuari (codusur, nome, codsupervisor, tipovend, bloqueio) VALUES (%s,%s,%s,'R',%s)
                       ON CONFLICT (codusur) DO UPDATE SET nome = EXCLUDED.nome, bloqueio = EXCLUDED.bloqueio""",
                    [(k, v['nome'], SUPERVISOR, 'N' if v['ativo'] else 'S') for k, v in vendedores.items()])

    # cliente: o código do ERP. Exceção: o que nasceu na plataforma (pré-cadastro) já tem código pelo documento
    cur.execute("SELECT substr(chave, 5), codigo FROM codigo_map WHERE tipo = 'cliente' AND chave LIKE 'doc:%'")
    por_doc = dict(cur.fetchall())
    for c in clientes.values():
        c['codcli'] = (por_doc.get(c['cnpj']) if len(c['cnpj']) >= 11 else None) or int(c['codpessoa'])
    cur.execute("SELECT codcli, codusur1 FROM pcclient")
    atuais = {} if recalcular else dict(cur.fetchall())
    dono = donos(notas, clientes, vendedores, regras.get('vendedor_padrao'))
    linhas = {c['codcli']: (c['codcli'], nome_cliente(c), nome_cliente(c), c['cidade'] or None, c['uf'] or None,
                            c['telefone'] or None,
                            trocas.get(c['codcli']) or atuais.get(c['codcli']) or dono[c['codpessoa']])
              for c in clientes.values()}
    cur.executemany("""INSERT INTO pcclient (codcli, cliente, fantasia, municent, estent, telent, codusur1, bloqueio)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,'N')
                       ON CONFLICT (codcli) DO UPDATE SET cliente = EXCLUDED.cliente, fantasia = EXCLUDED.fantasia,
                         municent = EXCLUDED.municent, estent = EXCLUDED.estent, telent = EXCLUDED.telent,
                         codusur1 = EXCLUDED.codusur1""", list(linhas.values()))

    # produto: só o que foi vendido na janela; a divisão já gravada na base não muda
    validas = {(n['empresa'], n['idmaster']) for n in notas if not n['cancelada']}
    vendidos = {(i['empresa'], i['codproduto']) for i in itens if (i['empresa'], i['idmaster']) in validas}
    cur.execute("SELECT codepto, descricao FROM pcdepto")
    cod_div = {d: c for c, d in cur.fetchall()}
    for k, p in produtos.items():
        p['codprod'] = int(p['codproduto']) if k in vendidos else None
        if p['codprod'] is None:
            continue
        div = divisao_do_produto(p['nome'], regras.get('divisoes', []))
        if div not in cod_div:
            cod_div[div] = max(cod_div.values(), default=0) + 1
            cur.execute("INSERT INTO pcdepto VALUES (%s,%s)", (cod_div[div], div))
            cur.execute("INSERT INTO pcsecao VALUES (%s,%s) ON CONFLICT DO NOTHING", (cod_div[div], div))
            cur.execute("INSERT INTO pcfornec (codfornec, fornecedor, fantasia) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                        (cod_div[div], div, div))
        d = cod_div[div]
        cur.execute("""INSERT INTO pcprodut (codprod, descricao, codepto, codsec, codfornec, embalagem, revenda)
                       VALUES (%s,%s,%s,%s,%s,%s,'S')
                       ON CONFLICT (codprod) DO UPDATE SET descricao = EXCLUDED.descricao, embalagem = EXCLUDED.embalagem""",
                    (p['codprod'], ' '.join(p['nome'].split()), d, d, d, (p['unidade'] or '').lower() or None))
    for n in notas:
        n['codcli'] = (clientes.get((n['empresa'], n['codpessoa'])) or {}).get('codcli')


def relatorio(notas, itens, clientes, produtos, vendedores, regras):
    validas = [n for n in notas if not n['cancelada']]
    sit0 = [n for n in notas if n['situacao'] == '0']
    print(f"notas de venda: {len(notas)} · válidas {len(validas)} · R$ {sum(n['valor'] for n in validas):,.2f} (com ST) · "
          f"de {min(n['data'] for n in notas)} a {max(n['data'] for n in notas)}")
    ids = {(n['empresa'], n['idmaster']) for n in validas}
    print(f"itens das válidas (sem ST): R$ {sum(i['valor'] for i in itens if (i['empresa'], i['idmaster']) in ids):,.2f}")
    print(f"situação 0 (nota cancelada, venda de pé no ERP): {len(sit0)} · R$ {sum(n['valor'] for n in sit0):,.2f} · "
          f"{'CONTA como venda' if regras.get('situacao_0_e_venda') else 'fora da venda'}")
    sem_cli = [n for n in validas if (n['empresa'], n['codpessoa']) not in clientes]
    sem_prod = {i['codproduto'] for i in itens if (i['empresa'], i['codproduto']) not in produtos}
    print(f"clientes: {len(clientes)} · produtos no cadastro: {len(produtos)} · vendedores: {len(vendedores)} · "
          f"notas sem cliente: {len(sem_cli)} · produtos sem cadastro: {len(sem_prod)}")
    d = Counter(donos(notas, clientes, vendedores, regras.get('vendedor_padrao')).values())
    print('donos da carteira (regra, sem as trocas da plataforma):',
          {(vendedores.get(k) or {}).get('nome', k): v for k, v in d.most_common()})


def carregar(pasta, regras, aplicar=False, recalcular=False, forcar=False):
    from dotenv import load_dotenv
    from planilha_vendas import conectar
    load_dotenv(base.APP / '.env')
    banco = os.getenv('ANALYTICS_DB_NAME', '')
    if not banco or 'demo' in banco:
        raise SystemExit(f"ANALYTICS_DB_NAME='{banco}': aponte para o banco analítico do cliente.")
    notas, itens, clientes, produtos, vendedores = ler(pasta, regras)
    relatorio(notas, itens, clientes, produtos, vendedores, regras)
    c = conectar(banco)
    app_c = base._app_conn()
    try:
        with c.cursor() as cur:
            base.conferir_tamanho(cur, len(notas), forcar)
        if not aplicar:
            print('\n(relatório — nada gravado; rode com --aplicar)')
            return
        import carteira_dono
        import equipe
        import sincronia_clientes
        trocas = carteira_dono.trocas(app_c)          # a troca feita na plataforma já entra junto com a carga
        with c.cursor() as cur:
            _preparar_base(cur, regras)
            _cadastros(cur, notas, itens, clientes, produtos, vendedores, regras, trocas, recalcular)
            base.gravar(cur, notas, itens, clientes, produtos)
            print(f"prazo, vencimentos e modalidade (notas): {base.gravar_notas_extra(cur, ler_notas_extra(pasta, regras))}")
            print(f"compras (itens): {base.gravar_compras(cur, ler_compras(pasta, regras))}")
        c.commit()
        print('equipe da plataforma (criados aqui, desativados):', equipe.reaplicar(app_c, c))
        import pedido
        pedido.garantir_tabelas(app_c)
        print('sincronia com o app:', sincronia_clientes.sincronizar(app_c, c))
        base._faturar_pelo_erp(app_c, c)
        base._venda_e_regras(c, app_c, date.fromisoformat(regras.get('desde', DESDE)))
        print(f"gravado em {banco} ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)")
    finally:
        app_c.close()
        c.close()


def main(argv):
    if len(argv) >= 5 and argv[1] == 'exportar-direto':
        desde = argv[5] if len(argv) > 5 else DESDE
        base.exportar_direto(argv[2], argv[3], argv[4], desde, sql=sql_direto(desde), blocos_erp=BLOCOS)
    elif len(argv) >= 4 and argv[1] == 'carregar':
        carregar(argv[2], json.loads(Path(argv[3]).read_text(encoding='utf-8')), '--aplicar' in argv,
                 '--recalcular-donos' in argv, '--forcar' in argv)
    elif len(argv) >= 2 and argv[1] == 'conferir':
        base.conferir()
    else:
        raise SystemExit(__doc__)


if __name__ == '__main__':
    main(sys.argv)
