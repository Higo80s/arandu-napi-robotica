"""Valor mensal da modalidade: formatação no form não pode zerar ao salvar."""
from decimal import Decimal
from pathlib import Path

from blueprints.editais import clean_currency

ROOT = Path(__file__).resolve().parents[2]


def test_clean_currency_formato_br_com_milhar():
    assert clean_currency('2.100,00') == Decimal('2100.00')
    assert clean_currency('R$ 3.100,00') == Decimal('3100.00')


def test_clean_currency_formato_quebrado_virgulas_duplas():
    """Bug do template: {:,.2f}.replace('.', ',') gerava '3,100,00' e virava 0."""
    assert clean_currency('3,100,00') == Decimal('3100.00')
    assert clean_currency('\n                    3,100,00') == Decimal('3100.00')


def test_clean_currency_nao_zera_valores_comuns_do_form():
    assert clean_currency('700,00') == Decimal('700.00')
    assert clean_currency('0,00') == Decimal('0.00')
    assert clean_currency('2100.00') == Decimal('2100.00')


def test_format_currency_filter_roundtrip_com_clean():
    """O valor exibido no input de editar modalidade deve sobreviver ao POST."""
    from app import format_currency_filter

    for raw in (3100, Decimal('3100.00'), 700.0, Decimal('0.00'), Decimal('2100.50')):
        shown = format_currency_filter(raw)
        assert clean_currency(shown) == Decimal(str(float(raw))).quantize(Decimal('0.01'))


def test_template_modalidades_usa_format_currency_no_input():
    texto = (ROOT / 'templates' / 'editais' / 'modalidades.html').read_text(encoding='utf-8')
    assert 'valor_mensal|format_currency' in texto
    assert '"{:,.2f}".format' not in texto


def test_form_bolsista_preenche_valor_parcela_com_data_valor():
    texto = (ROOT / 'templates' / 'bolsistas' / 'form.html').read_text(encoding='utf-8')
    assert 'dataset.valor' in texto
    assert 'updateValorParcelaDisplay' in texto
    assert "modalidadeSelect.addEventListener('change'" in texto