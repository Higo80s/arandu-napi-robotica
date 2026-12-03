from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify
from flask_login import login_required, current_user
from datetime import date, datetime
from dateutil.relativedelta import relativedelta
import re
from decimal import Decimal

# [REFATORACAO] Imports centralizados
from extensions import db
from models import (
    Edital, Bolsista, Modalidade, ProapDistribuicao, Campus, ProgramaAcademico,
    EditalRegra, RodadaSelecao, EtapaCronograma, Candidatura, ComentarioEdital,
)
from utils import parse_flexible_date, sanitizar_cpf
from forms.edital_form import EditalForm
from services.edital_service import EditalService
from audit import log_action
from decorators import admin_required, require_role
from utils.permissions import apply_user_scope, filter_editais_by_scope  # [V22] Filtros de escopo hierárquico
from sqlalchemy import not_, func, and_

editais_bp = Blueprint('editais', __name__)

# --- HELPERS ---

_STATUS_FILTRO_ORDEM = (
    'SEL_INSCRITO',
    'SEL_SELECIONADO',
    'SEL_EXCEDENTE',
    'SEL_REJEITADO',
    'AGUARDANDO_IMPLANTACAO',
    'ATIVO',
    'FINALIZANDO',
    'ULTIMA_PARCELA',
    'EM_LICENCA',
    'INATIVO',
    'CANCELAMENTO_REQUERIDO',
    'VENCIDO',
)

_SEL_STATUS_LABEL = {
    'SEL_INSCRITO': 'Seleção · Inscrito',
    'SEL_SELECIONADO': 'Seleção · Selecionado',
    'SEL_EXCEDENTE': 'Seleção · Excedente',
    'SEL_REJEITADO': 'Seleção · Rejeitado',
}

_SEL_STATUS_CLASS = {
    'SEL_INSCRITO': 'badge-secondary',
    'SEL_SELECIONADO': 'badge-success',
    'SEL_EXCEDENTE': 'badge-warning',
    'SEL_REJEITADO': 'badge-danger',
}

# Chaves canônicas para filtro por tipo de bolsa (Modalidade.nivel é texto livre).
_TIPO_MODALIDADE_ORDEM = (
    'MESTRADO',
    'DOUTORADO',
    'IC_GRAD',
    'IC_JUNIOR',
    'OUTRO',
    'SEM_MODALIDADE',
)

_TIPO_MODALIDADE_LABEL = {
    'MESTRADO': 'Mestrado',
    'DOUTORADO': 'Doutorado',
    'IC_GRAD': 'Iniciação Científica (graduação)',
    'IC_JUNIOR': 'Iniciação Científica Júnior',
    'OUTRO': 'Outras modalidades',
    'SEM_MODALIDADE': 'Sem modalidade',
}


def _classificar_tipo_modalidade(nivel_raw):
    """Normaliza Modalidade.nivel / texto livre em chave de filtro."""
    if not nivel_raw or not str(nivel_raw).strip() or str(nivel_raw).strip() == '—':
        return 'SEM_MODALIDADE'
    n = str(nivel_raw).upper()
    n = (
        n.replace('Á', 'A').replace('À', 'A').replace('Ã', 'A')
        .replace('É', 'E').replace('Ê', 'E')
        .replace('Í', 'I')
        .replace('Ó', 'O').replace('Õ', 'O')
        .replace('Ú', 'U').replace('Ü', 'U')
        .replace('Ç', 'C')
    )
    if 'JUNIOR' in n or 'JR' in n.split():
        return 'IC_JUNIOR'
    if 'INICIAC' in n or n.startswith('IC ') or n == 'IC':
        return 'IC_GRAD'
    if 'DOUTOR' in n and 'POS' not in n:
        return 'DOUTORADO'
    if 'MESTR' in n:
        return 'MESTRADO'
    return 'OUTRO'


def _parcela_bolsista_label(bolsista, hoje=None):
    """Retorna (rótulo '7/10', chave numérica para ordenação) ou ('—', -1)."""
    from utils.date_utils import calcular_parcelas

    hoje = hoje or date.today()
    total = bolsista.meses_duracao or 0
    if not bolsista.data_inicio_bolsa or not total:
        return '—', -1
    ref = hoje
    if bolsista.data_desligamento and bolsista.data_desligamento < ref:
        ref = bolsista.data_desligamento
    if bolsista.data_fim_bolsa and bolsista.data_fim_bolsa < ref:
        ref = bolsista.data_fim_bolsa
    atual = calcular_parcelas(
        bolsista.data_inicio_bolsa, ref, bolsista.data_desligamento
    )
    if not atual or atual < 1:
        return '—', -1
    if atual > total:
        atual = total
    return f'{atual}/{total}', atual


def _bolsistas_edital_lista(edital):
    """Linhas unificadas: candidaturas em seleção + bolsistas do edital."""
    from core.status_engine import StatusEngine

    bolsistas = Bolsista.query.filter_by(edital_id=edital.id).all()
    cpfs_bolsistas = {sanitizar_cpf(b.cpf) for b in bolsistas if sanitizar_cpf(b.cpf)}
    hoje = date.today()

    cands = (
        Candidatura.query.join(RodadaSelecao)
        .filter(
            RodadaSelecao.edital_id == edital.id,
            Candidatura.status != 'EFETIVADO',
        )
        .all()
    )

    rows = []
    n_implantacao = 0
    n_ativos = 0
    n_selecao = 0
    status_seen = {}
    tipo_seen = {}

    for c in cands:
        cpf_key = sanitizar_cpf(c.cpf)
        if cpf_key and cpf_key in cpfs_bolsistas:
            continue
        st = (c.status or 'INSCRITO').upper()
        key = f'SEL_{st}'
        if key in _SEL_STATUS_LABEL:
            label = _SEL_STATUS_LABEL[key]
            css = _SEL_STATUS_CLASS[key]
        else:
            key = 'SEL_INSCRITO'
            label = f'Seleção · {st.title()}'
            css = 'badge-secondary'
        status_seen[key] = label
        n_selecao += 1
        # Candidatura ainda sem modalidade de bolsa
        nivel = '—'
        tipo_key = 'SEM_MODALIDADE'
        tipo_seen[tipo_key] = _TIPO_MODALIDADE_LABEL[tipo_key]
        rows.append({
            'kind': 'candidatura',
            'id': c.id,
            'nome': c.nome,
            'modalidade': nivel,
            'parcela': '—',
            'parcela_num': -1,
            'tipo_key': tipo_key,
            'status_key': key,
            'status_label': label,
            'status_class': css,
            'href': url_for('bolsistas.novo', candidatura_id=c.id),
            'implantacao_pendente': False,
            'em_selecao': True,
            '_ord': (0, (c.nome or '').lower()),
        })

    for b in bolsistas:
        key = b.check_status_validity()
        display = StatusEngine.get_display_data(key)
        status_seen.setdefault(key, display['label'])
        if b.implantacao_pendente:
            n_implantacao += 1
            ord_pri = 1
        elif b.ativo:
            n_ativos += 1
            ord_pri = 2
        else:
            ord_pri = 3
        nivel = b.modalidade.nivel if b.modalidade else '—'
        tipo_key = _classificar_tipo_modalidade(nivel)
        tipo_seen[tipo_key] = _TIPO_MODALIDADE_LABEL.get(tipo_key, tipo_key)
        parcela_lbl, parcela_num = _parcela_bolsista_label(b, hoje=hoje)
        rows.append({
            'kind': 'bolsista',
            'id': b.id,
            'nome': b.nome,
            'modalidade': nivel or '—',
            'parcela': parcela_lbl,
            'parcela_num': parcela_num,
            'tipo_key': tipo_key,
            'status_key': key,
            'status_label': display['label'],
            'status_class': display['class'],
            'href': url_for('bolsistas.editar', id=b.id),
            'implantacao_pendente': bool(b.implantacao_pendente),
            'em_selecao': False,
            '_ord': (ord_pri, (b.nome or '').lower()),
        })

    rows.sort(key=lambda r: r['_ord'])
    for r in rows:
        r.pop('_ord', None)

    status_filtros = [
        {'key': k, 'label': status_seen[k]}
        for k in _STATUS_FILTRO_ORDEM if k in status_seen
    ]
    status_filtros.extend(
        {'key': k, 'label': v}
        for k, v in status_seen.items()
        if k not in _STATUS_FILTRO_ORDEM
    )

    # Preferir rótulos das modalidades cadastradas no edital quando baterem a chave.
    for mod in (edital.modalidades or []):
        tk = _classificar_tipo_modalidade(mod.nivel)
        if tk in tipo_seen and mod.nivel:
            tipo_seen[tk] = mod.nivel

    tipo_filtros = [
        {'key': k, 'label': tipo_seen[k]}
        for k in _TIPO_MODALIDADE_ORDEM if k in tipo_seen
    ]
    tipo_filtros.extend(
        {'key': k, 'label': v}
        for k, v in tipo_seen.items()
        if k not in _TIPO_MODALIDADE_ORDEM
    )

    contagens = {
        'selecao': n_selecao,
        'implantacao': n_implantacao,
        'ativos': n_ativos,
    }
    return rows, status_filtros, tipo_filtros, contagens


def clean_currency(val):
    """
    Limpa e converte strings monetárias para Decimal (focada em R$).
    Aceita: "2.100,00", "2100,00", "R$ 2.100,00", "2100.00"
    Também tolera o formato quebrado "3,100,00" (milhar e decimal com vírgula).
    """
    if val is None or val == '': return Decimal('0')
    if isinstance(val, Decimal): return val
    if isinstance(val, (int, float)): return Decimal(str(val))
    
    # Remove R$, espaços e outros caracteres não numéricos exceto ponto e vírgula
    cleaned = re.sub(r'[^\d,.]', '', str(val)).strip()
    
    if not cleaned: return Decimal('0')

    # Lógica Inteligente de Separador
    if ',' in cleaned and '.' in cleaned:
        # Se a vírgula vier depois do ponto, assume formato BR: 1.234,56
        if cleaned.rfind(',') > cleaned.rfind('.'):
            cleaned = cleaned.replace('.', '').replace(',', '.')
        else:
            # Formato US: 1,234.56
            cleaned = cleaned.replace(',', '')
    elif cleaned.count(',') > 1:
        # Formato quebrado gerado por "{:,.2f}".replace('.', ','): "3,100,00"
        # Última vírgula = decimal; demais = milhar.
        parts = cleaned.split(',')
        cleaned = ''.join(parts[:-1]) + '.' + parts[-1]
    elif ',' in cleaned:
        # Apenas vírgula: 1234,56
        cleaned = cleaned.replace(',', '.')
    elif cleaned.count('.') > 1:
        # "3.100.00" inválido → última casa decimal
        parts = cleaned.split('.')
        cleaned = ''.join(parts[:-1]) + '.' + parts[-1]
    
    try:
        return Decimal(cleaned)
    except (ValueError, Exception):
        return Decimal('0')

# --- ROUTES: EDITAIS ---

@editais_bp.route('/editais')
def index():
    from flask_login import current_user
    
    # [V11.5] Monitoria Inteligente: Termômetro de Ocupação
    # Subquery para contar bolsistas ativos por edital
    contagem_ativos = db.session.query(
        Bolsista.edital_id,
        func.count(Bolsista.id).label('total_ativos')
    ).filter(Bolsista.ativo == True).group_by(Bolsista.edital_id).subquery()

    # Query principal unindo o Edital com o contador
    query = db.session.query(Edital, contagem_ativos.c.total_ativos).outerjoin(
        contagem_ativos, Edital.id == contagem_ativos.c.edital_id
    )
    
    # [V22] Filtro de Escopo Hierárquico
    query = filter_editais_by_scope(query, current_user)
    
    editais_data = query.order_by(Edital.data_fim.desc().nullsfirst()).all()
    
    return render_template('editais/index.html', editais=editais_data, hoje=date.today())

@editais_bp.route('/editais/novo', methods=['GET', 'POST'])
@admin_required
def novo():
    form = EditalForm()

    if form.validate_on_submit():
        success, result = EditalService.create_edital(form.data)
        if success:
            flash('Edital criado com sucesso!', 'success')
            return redirect(url_for('editais.index'))
        else:
            flash(f'Erro ao salvar edital: {result}', 'danger')
            
    return render_template('editais/form.html', form=form, edital=None)

@editais_bp.route('/editais/<int:id>/editar', methods=['GET', 'POST'])
@admin_required
def editar(id):
    edital = Edital.query.get_or_404(id)
    form = EditalForm(obj=edital)
    
    if form.validate_on_submit():
        success, result = EditalService.update_edital(id, form.data)
        if success:
            flash('Edital atualizado com sucesso!', 'success')
            return redirect(url_for('editais.editar', id=id))
        else:
            flash(f'Erro ao atualizar edital: {result}', 'danger')

    rows, status_filtros, tipo_filtros, contagens = _bolsistas_edital_lista(edital)
    return render_template(
        'editais/form.html',
        form=form,
        edital=edital,
        bolsistas_edital=rows,
        bolsistas_status_filtros=status_filtros,
        bolsistas_tipo_filtros=tipo_filtros,
        bolsistas_n_selecao=contagens['selecao'],
        bolsistas_n_implantacao=contagens['implantacao'],
        bolsistas_n_ativos=contagens['ativos'],
    )

@editais_bp.route('/editais/<int:id>/excluir', methods=['POST'])
@admin_required
def excluir(id):
    edital = Edital.query.get_or_404(id)
    num = edital.numero
    db.session.delete(edital)
    db.session.commit()
    log_action('DELETE_EDITAL', tabela='editais', registro_id=id, detalhes=f"Edital {num} deleted")
    flash('Edital excluído com sucesso!', 'success')
    return redirect(url_for('editais.index'))

@editais_bp.route('/editais/<int:id>/orcamento', methods=['POST'])
@admin_required
def orcamento(id):
    edital = Edital.query.get_or_404(id)
    try:
        val_str = request.form['orcamento']
        if val_str:
            clean = re.sub(r'[^\d,]', '', val_str).replace(',', '.')
            edital.orcamento_total = Decimal(clean)
        else:
            edital.orcamento_total = Decimal('0')
            
        db.session.commit()
        log_action('UPDATE_ORCAMENTO', tabela='editais', registro_id=edital.id, detalhes=f"New Total: {edital.orcamento_total}")
        flash('Orçamento atualizado com sucesso!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao atualizar orçamento: {e}', 'danger')
        
    return redirect(url_for('editais.modalidades_gerenciar', id=id))

# --- ROUTES: REGRAS DINAMICAS (AJAX) ---

@editais_bp.route('/api/editais/<int:id>/regras', methods=['POST'])
@login_required
def adicionar_regra(id):
    from flask import jsonify
    edital = Edital.query.get_or_404(id)
    try:
        data = request.get_json()
        if not data or not data.get('descricao'):
            return jsonify({'success': False, 'error': 'Descrição é obrigatória.'}), 400
            
        nova_regra = EditalRegra(
            edital_id=edital.id,
            descricao=data.get('descricao'),
            ordem=data.get('ordem', 0)
        )
        db.session.add(nova_regra)
        db.session.commit()
        return jsonify({'success': True, 'id': nova_regra.id, 'descricao': nova_regra.descricao, 'ordem': nova_regra.ordem})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

@editais_bp.route('/api/editais/regras/<int:regra_id>', methods=['DELETE'])
@login_required
def excluir_regra(regra_id):
    from flask import jsonify
    regra = EditalRegra.query.get_or_404(regra_id)
    try:
        db.session.delete(regra)
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

# --- ROUTES: MODALIDADES ---

@editais_bp.route('/editais/<int:id>/modalidades', methods=['GET', 'POST'])
@admin_required
def modalidades_gerenciar(id):
    edital = Edital.query.get_or_404(id)
    if request.method == 'POST':
        try:
            nova_mod = Modalidade(
                edital_id=edital.id,
                nivel=request.form['nivel'],
                vagas=int(request.form['vagas']),
                valor_mensal=clean_currency(request.form['valor_mensal']),
                max_meses=int(request.form['max_meses']) if request.form.get('max_meses') else None
            )
            db.session.add(nova_mod)
            db.session.commit()
            flash('Modalidade adicionada!', 'success')
            return redirect(url_for('editais.modalidades_gerenciar', id=id))
        except Exception as e:
            # app.logger not available directly on blueprint, use print/logging or current_app
            print(f"Erro ao adicionar modalidade: {e}")
            flash(f'Erro ao adicionar modalidade: {e}', 'danger')
            return redirect(url_for('editais.modalidades_gerenciar', id=id))
    
    # Dashboard Logic
    today = date.today()
    
    stats = {
        'total_vagas': 0,
        'total_ocupado': 0,
        'custo_mensal': Decimal('0'),
        'total_comprometido': Decimal('0'),
        'by_level': {}
    }
    
    for mod in edital.modalidades:
        occupied = 0
        
        # 1. Bolsistas
        for b in mod.bolsistas:
            if b.check_status_validity() == 'ATIVO':
                occupied += 1
                stats['custo_mensal'] += mod.valor_mensal
                
                if b.data_fim_bolsa and b.data_fim_bolsa > today:
                    diff = relativedelta(b.data_fim_bolsa, today)
                    meses_restantes = diff.years * 12 + diff.months
                    if b.data_fim_bolsa.day >= today.day:
                        meses_restantes += 1
                    stats['total_comprometido'] += (meses_restantes * mod.valor_mensal)

        # 2. Residentes
        for r in mod.residentes:
            if r.check_status_validity() == 'ATIVO' and r.recebe_bolsa:
                 stats['custo_mensal'] += mod.valor_mensal
                 if r.data_fim and r.data_fim > today:
                    diff = relativedelta(r.data_fim, today)
                    meses = diff.years * 12 + diff.months
                    stats['total_comprometido'] += (meses * mod.valor_mensal)
                
        # Aggregate Global
        stats['total_vagas'] += mod.vagas
        stats['total_ocupado'] += occupied
        
        # Aggregate by Level
        lvl = mod.nivel
        if lvl not in stats['by_level']:
            stats['by_level'][lvl] = {'vagas': 0, 'ocupado': 0, 'saldo': 0}
            
        stats['by_level'][lvl]['vagas'] += mod.vagas
        stats['by_level'][lvl]['ocupado'] += occupied
        stats['by_level'][lvl]['saldo'] = stats['by_level'][lvl]['vagas'] - stats['by_level'][lvl]['ocupado']

    # [NEW V10.8] Sincronização com o Modo Seleção (Vagas Globais)
    v_stats = EditalService.get_vacancy_stats(id)
    stats['total_ocupado_global'] = v_stats['total_ocupado']
    stats['saldo_global'] = v_stats['saldo']
    stats['selecionados_pendentes'] = v_stats['selecionados']

    return render_template('editais/modalidades.html', edital=edital, stats=stats)

@editais_bp.route('/modalidades/<int:id>/editar', methods=['GET', 'POST'])
@admin_required
def modalidades_editar(id):
    mod = Modalidade.query.get_or_404(id)
    edital_id = mod.edital_id
    
    if request.method == 'POST':
        mod.nivel = request.form['nivel']
        mod.vagas = int(request.form['vagas'])
        mod.valor_mensal = clean_currency(request.form['valor_mensal'])
        mod.max_meses = int(request.form['max_meses']) if request.form.get('max_meses') else None
        db.session.commit()
        flash('Modalidade atualizada!', 'success')
        return redirect(url_for('editais.modalidades_gerenciar', id=edital_id))
    
    edital = Edital.query.get_or_404(edital_id)
    return render_template('editais/modalidades.html', edital=edital, modalidade_edit=mod)

@editais_bp.route('/modalidades/<int:id>/excluir', methods=['POST'])
@admin_required
def modalidades_excluir(id):
    mod = Modalidade.query.get_or_404(id)
    edital_id = mod.edital_id
    db.session.delete(mod)
    db.session.commit()
    flash('Modalidade removida!', 'success')
    return redirect(url_for('editais.modalidades_gerenciar', id=edital_id))

# --- GESTÃO V10: SELEÇÃO E CRONOGRAMAS ---

@editais_bp.route('/editais/<int:id>/selecao', methods=['GET'])
@login_required
def painel_selecao(id):
    """
    Painel Principal de Gestão de Processos Seletivos.
    Visualiza as Rodadas (Chamadas) e seus Cronogramas.
    """
    edital = Edital.query.get_or_404(id)
    
    rodada_ativa_id = request.args.get('rodada_id', type=int)
    rodada_focada = None
    
    if rodada_ativa_id:
        rodada_focada = RodadaSelecao.query.get(rodada_ativa_id)
    elif edital.rodadas:
        rodada_focada = next((r for r in edital.rodadas if r.ativa), edital.rodadas[0])
        
    # Stats [REPLACED V10.8 with Global Logic]
    v_stats = EditalService.get_vacancy_stats(id)
    
    stats_rodada = {'inscritos': 0, 'selecionados': 0, 'excedentes': 0, 'efetivados': 0}
    if rodada_focada:
        stats_rodada['inscritos'] = len(rodada_focada.candidaturas)
        stats_rodada['selecionados'] = len([c for c in rodada_focada.candidaturas if c.status == 'SELECIONADO'])
        stats_rodada['excedentes'] = len([c for c in rodada_focada.candidaturas if c.status == 'EXCEDENTE'])
        stats_rodada['efetivados'] = len([c for c in rodada_focada.candidaturas if c.status == 'EFETIVADO'])
        
    # [NEW V10.9] Registro de CPFs efetivados para trava de idempotência
    from utils.idempotency import get_cpfs_efetivados_set, get_bolsistas_por_cpf_edital
    cpfs_efetivados = get_cpfs_efetivados_set()
    bolsistas_por_cpf = get_bolsistas_por_cpf_edital(id)
        
    return render_template('editais/selecao_painel.html', 
                           edital=edital, 
                           rodada_focada=rodada_focada,
                           campuses=Campus.query.all(),
                           programas=ProgramaAcademico.query.options(db.joinedload(ProgramaAcademico.campus)).filter(not_(ProgramaAcademico.nome_programa.ilike('%*%'))).order_by(ProgramaAcademico.nome_programa.asc()).all(),
                           dashboard_stats={
                               'total_vagas': v_stats['total_vagas'],
                               'bolsas_ativas': v_stats['bolsistas_ativos'],
                               'selecionados_pendentes': v_stats['selecionados'],
                               'total_ocupado': v_stats['total_ocupado'],
                               'saldo': v_stats['saldo']
                           },
                           funnel=stats_rodada,
                           cpfs_efetivados=cpfs_efetivados,
                           bolsistas_por_cpf=bolsistas_por_cpf)

@editais_bp.route('/editais/<int:id>/comentario', methods=['POST'])
@login_required
@require_role(['admin', 'master', 'gestor'])
def comentario_novo_edital(id):
    """Registra uma anotação no histórico do edital."""
    edital = Edital.query.get_or_404(id)
    texto = (request.form.get('novo_comentario') or request.form.get('texto') or '').strip()
    rodada_id = request.form.get('rodada_id', type=int)
    back = url_for('editais.painel_selecao', id=edital.id, rodada_id=rodada_id) if rodada_id else (
        url_for('editais.editar', id=edital.id) + '#historico-comentarios'
    )
    if not texto:
        flash('Digite o texto da anotação.', 'warning')
        return redirect(back)

    comentario = ComentarioEdital(edital_id=edital.id, texto=texto, user_id=current_user.id)
    db.session.add(comentario)
    db.session.commit()
    log_action('CREATE_COMENTARIO_EDITAL', tabela='comentarios_edital', registro_id=comentario.id, detalhes=f'edital_id={edital.id}')
    flash('Anotação registrada.', 'success')
    return redirect(back)

@editais_bp.route('/editais/comentario/<int:id>/editar', methods=['POST'])
@login_required
@require_role(['admin', 'master', 'gestor'])
def editar_comentario_edital(id):
    """Edita uma anotação do edital pelo autor ou por usuário de gestão."""
    comentario = ComentarioEdital.query.get_or_404(id)
    if current_user.role not in ('admin', 'master', 'gestor') and comentario.user_id != current_user.id:
        return jsonify({'success': False, 'message': 'Sem permissão para editar esta anotação.'}), 403

    texto = (request.form.get('texto') or '').strip()
    if not texto:
        return jsonify({'success': False, 'message': 'Texto não pode ser vazio.'}), 400

    comentario.texto = texto
    db.session.commit()
    return jsonify({'success': True, 'texto': comentario.texto})

@editais_bp.route('/editais/<int:id>/rodadas/nova', methods=['GET', 'POST'])
@login_required
def rodadas_nova(id):
    edital = Edital.query.get_or_404(id)
    if request.method == 'GET':
        return render_template('editais/rodada_form.html', edital=edital)

    try:
        max_ordem = db.session.query(func.coalesce(func.max(RodadaSelecao.ordem), -1)).filter_by(edital_id=edital.id).scalar()
        nova_rodada = RodadaSelecao(
            edital_id=edital.id,
            nome=request.form['nome'],
            data_inicio=parse_flexible_date(request.form['data_inicio']),
            data_fim=parse_flexible_date(request.form['data_fim']),
            descricao=request.form.get('descricao', ''),
            ativa=True,
            ordem=(max_ordem if max_ordem is not None else -1) + 1
        )
        db.session.add(nova_rodada)
        db.session.flush()

        # [NEW V10] Criação de Cronograma em Lote
        fases_nomes = request.form.getlist('fase_nome[]')
        fases_inicio = request.form.getlist('fase_inicio[]')
        fases_fim = request.form.getlist('fase_fim[]')

        for i, nome in enumerate(fases_nomes):
            if nome.strip():
                d_inicio = fases_inicio[i] if i < len(fases_inicio) else None
                d_fim = fases_fim[i] if i < len(fases_fim) else None
                
                etapa = EtapaCronograma(
                    rodada_id=nova_rodada.id,
                    nome=nome,
                    data_inicio=parse_flexible_date(d_inicio) if d_inicio else None,
                    data_limite=parse_flexible_date(d_fim) if d_fim else None,
                    ordem=i
                )
                db.session.add(etapa)

        db.session.commit()
        flash('Nova Rodada de Seleção criada com sucesso!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao criar rodada: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=id, rodada_id=nova_rodada.id))

@editais_bp.route('/rodadas/<int:id>/etapa/nova', methods=['POST'])
@login_required
def etapas_nova(id):
    rodada = RodadaSelecao.query.get_or_404(id)
    try:
        nova_etapa = EtapaCronograma(
            rodada_id=rodada.id,
            nome=request.form['nome'],
            link_publicacao=request.form.get('link_publicacao', ''),
            ordem=int(request.form.get('ordem', 0))
        )
        if request.form.get('data_inicio'):
             nova_etapa.data_inicio = parse_flexible_date(request.form['data_inicio'])
        if request.form.get('data_limite'):
             nova_etapa.data_limite = parse_flexible_date(request.form['data_limite'])

        db.session.add(nova_etapa)
        db.session.commit()
        flash('Etapa adicionada ao cronograma!', 'success')
    except Exception as e:
        flash(f'Erro ao adicionar etapa: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=rodada.edital_id, rodada_id=rodada.id))

@editais_bp.route('/rodadas/<int:id>/editar', methods=['GET', 'POST'])
@login_required
def rodadas_editar(id):
    rodada = RodadaSelecao.query.get_or_404(id)
    if request.method == 'GET':
         edital = Edital.query.get(rodada.edital_id)
         return render_template('editais/rodada_editar.html', rodada=rodada, edital=edital)

    try:
        rodada.nome = request.form['nome']
        rodada.data_inicio = parse_flexible_date(request.form['data_inicio'])
        rodada.data_fim = parse_flexible_date(request.form['data_fim'])
        rodada.descricao = request.form.get('descricao', '')
        db.session.commit()
        flash('Rodada atualizada com sucesso!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao atualizar: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=rodada.edital_id, rodada_id=rodada.id))

@editais_bp.route('/rodadas/<int:id>/excluir', methods=['POST'])
@login_required
def rodadas_excluir(id):
    rodada = RodadaSelecao.query.get_or_404(id)
    edital_id = rodada.edital_id
    try:
        EtapaCronograma.query.filter_by(rodada_id=id).delete()
        Candidatura.query.filter_by(rodada_id=id).delete()
        db.session.delete(rodada)
        db.session.commit()
        flash('Rodada excluída permanentemente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao excluir rodada: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=edital_id))

@editais_bp.route('/etapa/<int:id>/editar', methods=['POST'])
@login_required
def etapa_editar(id):
    etapa = EtapaCronograma.query.get_or_404(id)
    try:
        etapa.nome = request.form['nome']
        if request.form.get('data_inicio'):
            etapa.data_inicio = parse_flexible_date(request.form['data_inicio'])
        else:
            etapa.data_inicio = None
        if request.form.get('data_limite'):
            etapa.data_limite = parse_flexible_date(request.form['data_limite'])
        else:
            etapa.data_limite = None
        etapa.link_publicacao = request.form.get('link_publicacao', '')
        etapa.ordem = int(request.form.get('ordem', 0))
        db.session.commit()
        flash('Etapa atualizada!', 'success')
    except Exception as e:
        flash(f'Erro ao editar: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=etapa.rodada.edital_id, rodada_id=etapa.rodada_id))

@editais_bp.route('/etapa/<int:id>/excluir', methods=['POST'])
@login_required
def etapa_excluir(id):
    etapa = EtapaCronograma.query.get_or_404(id)
    rodada_id = etapa.rodada_id
    edital_id = etapa.rodada.edital_id
    try:
        db.session.delete(etapa)
        db.session.commit()
        flash('Etapa removida.', 'success')
    except Exception as e:
        flash(f'Erro ao remover: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=edital_id, rodada_id=rodada_id))

@editais_bp.route('/api/etapas/reordenar', methods=['POST'])
@login_required
def api_etapas_reordenar():
    from flask import jsonify
    try:
        data = request.get_json()
        etapas = data.get('etapas', [])
        
        for item in etapas:
            etapa = EtapaCronograma.query.get(int(item['id']))
            if etapa:
                etapa.ordem = int(item['ordem'])
        
        db.session.commit()
        return jsonify({'success': True, 'message': 'Ordem atualizada com sucesso!'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

@editais_bp.route('/api/rodadas/reordenar', methods=['POST'])
@login_required
@require_role(['admin', 'master', 'gestor'])
def api_rodadas_reordenar():
    try:
        data = request.get_json() or {}
        edital_id = data.get('edital_id')
        if not edital_id:
            return jsonify({'success': False, 'error': 'edital_id obrigatório'}), 400
        for item in data.get('rodadas') or []:
            rodada = RodadaSelecao.query.get(int(item['id']))
            if rodada and rodada.edital_id == int(edital_id):
                rodada.ordem = int(item['ordem'])
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

@editais_bp.route('/api/candidaturas/reordenar', methods=['POST'])
@login_required
@require_role(['admin', 'master', 'gestor'])
def api_candidaturas_reordenar():
    try:
        data = request.get_json() or {}
        rodada_id = data.get('rodada_id')
        if not rodada_id:
            return jsonify({'success': False, 'error': 'rodada_id obrigatório'}), 400
        for item in data.get('candidaturas') or []:
            candidatura = Candidatura.query.get(int(item['id']))
            if candidatura and candidatura.rodada_id == int(rodada_id):
                candidatura.ordem = int(item['ordem'])
        db.session.commit()
        return jsonify({'success': True})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

@editais_bp.route('/rodadas/<int:id>/candidatura/nova', methods=['GET', 'POST'])
@login_required
def candidatura_nova(id):
    rodada = RodadaSelecao.query.get_or_404(id)
    if request.method == 'GET':
        from sqlalchemy import not_
        from models import Campus
        edital = Edital.query.get(rodada.edital_id)
        campuses = Campus.query.order_by(Campus.nome.asc()).all()
        programas = ProgramaAcademico.query.options(db.joinedload(ProgramaAcademico.campus)).filter(not_(ProgramaAcademico.nome_programa.ilike('%*%'))).order_by(ProgramaAcademico.nome_programa.asc()).all()
        return render_template('editais/candidatura_form.html', rodada=rodada, edital=edital, programas=programas, campuses=campuses)

    try:
        cpf = request.form['cpf']
        cpf = sanitizar_cpf(cpf) if sanitizar_cpf else cpf
        max_ordem = db.session.query(func.coalesce(func.max(Candidatura.ordem), -1)).filter_by(rodada_id=rodada.id).scalar()
        nova_cand = Candidatura(
            rodada_id=rodada.id,
            nome=request.form['nome'],
            cpf=cpf,
            email=request.form['email'],
            campus_id=int(request.form.get('campus_id')) if request.form.get('campus_id') else None,
            programa_id=int(request.form.get('programa_id')) if request.form.get('programa_id') else None,
            numero_sei=request.form.get('numero_sei'),
            numero_formulario=request.form.get('numero_formulario'),
            orientador=request.form.get('orientador'),
            email_orientador=request.form.get('email_orientador'),
            projeto_pesquisa=request.form.get('projeto_pesquisa'),
            cidade=request.form.get('cidade'),
            instituicao=request.form.get('instituicao'),
            anotacoes=request.form.get('anotacoes'),
            status='INSCRITO',
            data_submissao=datetime.now(),
            ordem=(max_ordem if max_ordem is not None else -1) + 1
        )
        db.session.add(nova_cand)
        db.session.commit()
        flash('Candidato inscrito com sucesso!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao inscrever: {str(e)}', 'error')
    return redirect(url_for('editais.painel_selecao', id=rodada.edital_id, rodada_id=rodada.id))

@editais_bp.route('/candidatura/<int:id>/status', methods=['POST'])
@login_required
def candidatura_status(id):
    cand = Candidatura.query.get_or_404(id)
    novo_status = request.form['status']
    if novo_status in ['INSCRITO', 'SELECIONADO', 'EXCEDENTE', 'REJEITADO', 'EFETIVADO']:
        old_status = cand.status
        # [NEW V10.8] Validação de Vagas Globais: Impede selecionar se não houver saldo
        if novo_status == 'SELECIONADO' and old_status != 'SELECIONADO':
            v_stats = EditalService.get_vacancy_stats(cand.rodada.edital_id)
            if v_stats['saldo'] <= 0:
                flash(f"Erro: Limite de Vagas Esgotado ({v_stats['total_vagas']} vagas). Não é possível selecionar mais candidatos.", 'danger')
                return redirect(url_for('editais.painel_selecao', id=cand.rodada.edital_id, rodada_id=cand.rodada_id))

        cand.status = novo_status
        db.session.commit()
        flash(f'Status atualizado para {novo_status}.', 'success')
    return redirect(url_for('editais.painel_selecao', id=cand.rodada.edital_id, rodada_id=cand.rodada_id))

@editais_bp.route('/candidatura/<int:id>/promover', methods=['POST'])
@login_required
def candidatura_promover(id):
    from services.bolsista_service import BolsistaService

    cand = Candidatura.query.get_or_404(id)
    edital_id = cand.rodada.edital_id
    rodada_id = cand.rodada_id
    if cand.status != 'SELECIONADO':
        flash('Apenas candidatos com status SELECIONADO podem ser promovidos.', 'warning')
        return redirect(url_for('editais.painel_selecao', id=edital_id, rodada_id=rodada_id))

    # Se já existe bolsista com o mesmo CPF neste edital, vincula em vez de criar outro.
    existente = BolsistaService.find_by_cpf_edital(cand.cpf, edital_id)
    if existente:
        ok, result = BolsistaService.vincular_candidatura_existente(cand, bolsista=existente)
        if ok:
            flash(
                f'Candidatura vinculada ao cadastro existente de {existente.nome} '
                f'(#{existente.id}). Nenhum novo bolsista foi criado.',
                'success',
            )
            return redirect(url_for('bolsistas.editar', id=existente.id))
        flash(result or 'Não foi possível vincular a candidatura.', 'warning')
        return redirect(url_for('editais.painel_selecao', id=edital_id, rodada_id=rodada_id))

    return redirect(url_for('bolsistas.novo', candidatura_id=cand.id))


@editais_bp.route('/candidatura/<int:id>/vincular', methods=['POST'])
@login_required
def candidatura_vincular(id):
    """Efetiva candidatura apontando para bolsista já cadastrado no mesmo edital."""
    from services.bolsista_service import BolsistaService

    cand = Candidatura.query.get_or_404(id)
    edital_id = cand.rodada.edital_id
    rodada_id = cand.rodada_id
    if cand.status not in ('SELECIONADO', 'EXCEDENTE', 'INSCRITO'):
        flash('Esta candidatura não pode ser vinculada neste status.', 'warning')
        return redirect(url_for('editais.painel_selecao', id=edital_id, rodada_id=rodada_id))

    ok, result = BolsistaService.vincular_candidatura_existente(cand)
    if ok:
        bolsista = result
        flash(
            f'Candidatura vinculada ao cadastro existente de {bolsista.nome} (#{bolsista.id}).',
            'success',
        )
        return redirect(url_for('bolsistas.editar', id=bolsista.id))
    flash(result or 'Nenhum bolsista com este CPF neste edital.', 'warning')
    return redirect(url_for('editais.painel_selecao', id=edital_id, rodada_id=rodada_id))

@editais_bp.route('/rodadas/<int:id>/imprimir', methods=['GET'])
@login_required
def rodadas_imprimir_lista(id):
    rodada = RodadaSelecao.query.get_or_404(id)
    priority_map = {'EFETIVADO': 0, 'SELECIONADO': 1, 'EXCEDENTE': 2, 'INSCRITO': 3, 'DESCLASSIFICADO': 4}
    candidatos = sorted(rodada.candidaturas, key=lambda c: (priority_map.get(c.status, 9), c.nome))
    return render_template('editais/print_lista.html', rodada=rodada, candidatos=candidatos, agora=datetime.now())

# === MODALIDADES API ===
@editais_bp.route('/api/modalidades/<int:edital_id>')
@login_required
def api_modalidades(edital_id):
    modalidades = Modalidade.query.filter_by(edital_id=edital_id).all()
    return jsonify([{
        'id': m.id,
        'nivel': m.nivel,
        # float evita Decimal→string no JSON e facilita o preenchimento do valor no form
        'valor': float(m.valor_mensal) if m.valor_mensal is not None else None,
        'vagas': m.vagas,
        'max_meses': m.max_meses
    } for m in modalidades])
