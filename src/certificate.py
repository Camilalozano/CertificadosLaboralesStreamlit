"""Generación Word adaptada de generador_masivo_certificadoslaborales.py.

Conserva la estructura de ATENEA y corrige moneda, identificación y salidas en memoria.
"""
import base64
import calendar
import io
import re
import unicodedata
from pathlib import Path
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from .network import SourceError, allowed_url, DOCUMENT_HOST

MONTHS = ('enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre').split()


def valor_documento_texto(value):
    value = str(value or '').strip()
    return re.sub(r'^(\d+)\.0+$', r'\1', value)


def _apocopar_uno(words):
    words = words.strip()
    if words.endswith('veintiuno'):
        return words[:-len('veintiuno')] + 'veintiún'
    if words.endswith('uno'):
        return words[:-len('uno')] + 'un'
    return words


def _number_under_thousand(number):
    units = ('cero', 'uno', 'dos', 'tres', 'cuatro', 'cinco', 'seis', 'siete', 'ocho', 'nueve',
             'diez', 'once', 'doce', 'trece', 'catorce', 'quince', 'dieciséis', 'diecisiete',
             'dieciocho', 'diecinueve')
    twenties = ('veinte', 'veintiuno', 'veintidós', 'veintitrés', 'veinticuatro', 'veinticinco',
                'veintiséis', 'veintisiete', 'veintiocho', 'veintinueve')
    tens = {3: 'treinta', 4: 'cuarenta', 5: 'cincuenta', 6: 'sesenta',
            7: 'setenta', 8: 'ochenta', 9: 'noventa'}
    hundreds = {2: 'doscientos', 3: 'trescientos', 4: 'cuatrocientos', 5: 'quinientos',
                6: 'seiscientos', 7: 'setecientos', 8: 'ochocientos', 9: 'novecientos'}

    if number < 20:
        return units[number]
    if number < 30:
        return twenties[number - 20]
    if number < 100:
        decade, unit = divmod(number, 10)
        return tens[decade] if unit == 0 else f'{tens[decade]} y {units[unit]}'
    if number == 100:
        return 'cien'
    hundred, remainder = divmod(number, 100)
    prefix = 'ciento' if hundred == 1 else hundreds[hundred]
    return prefix if remainder == 0 else f'{prefix} {_number_under_thousand(remainder)}'


def _number_words_es(number):
    if number == 0:
        return 'cero'
    if number < 1000:
        return _apocopar_uno(_number_under_thousand(number))

    parts = []
    remainder = number
    for scale, singular, plural in ((1_000_000_000_000, 'billón', 'billones'),
                                    (1_000_000, 'millón', 'millones')):
        group, remainder = divmod(remainder, scale)
        if group:
            quantity = 'un' if group == 1 else _number_words_es(group)
            parts.append(f'{quantity} {singular if group == 1 else plural}')

    thousands, remainder = divmod(remainder, 1000)
    if thousands == 1:
        parts.append('mil')
    elif thousands:
        parts.append(f'{_number_words_es(thousands)} mil')
    if remainder:
        parts.append(_number_words_es(remainder))
    return ' '.join(parts)


def formatear_valor_pesos(value):
    raw = str(value or '').strip()
    if not raw:
        return 'No informado'
    # Oracle usa punto decimal. Solo los valores con grupos de tres se interpretan como miles.
    raw = re.sub(r'(?i)M/CTE\.?|COP|PESOS|\$|\s', '', raw)
    if re.fullmatch(r'-?\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?', raw):
        raw = raw.replace('.', '').replace(',', '.')
    elif re.fullmatch(r'-?\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?', raw):
        raw = raw.replace(',', '')
    elif ',' in raw and '.' not in raw:
        raw = raw.replace(',', '.')
    try:
        amount = Decimal(raw)
        if not amount.is_finite() or amount < 0:
            raise InvalidOperation
        amount = amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise SourceError('El valor del contrato no es un número válido. Revíselo antes de generar.') from None

    pesos = int(amount)
    centavos = int((amount - Decimal(pesos)) * 100)
    numeric = f'{pesos:,}'.replace(',', '.')
    if centavos:
        numeric += f',{centavos:02d}'

    amount_words = _number_words_es(pesos).capitalize()
    if pesos == 1:
        currency_words = 'peso'
    elif pesos >= 1_000_000 and pesos % 1_000_000 == 0:
        currency_words = 'de pesos'
    else:
        currency_words = 'pesos'
    if centavos:
        amount_words = f'{amount_words} {currency_words} con {centavos:02d}/100'
    else:
        amount_words = f'{amount_words} {currency_words}'
    return f'{amount_words} (${numeric}) M/CTE'

def parse_date(value):
    value = str(value or '').split('((')[0].strip()
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).date()
    except ValueError:
        for fmt in ('%d/%m/%Y', '%Y/%m/%d', '%d-%m-%Y'):
            try:
                return datetime.strptime(value, fmt).date()
            except ValueError:
                pass
    raise SourceError('Use fechas AAAA-MM-DD o DD/MM/AAAA, o deje el campo vacío si no está informado.')


def formatear_fecha_larga(value):
    day = parse_date(value)
    return f'{day.day} de {MONTHS[day.month-1]} de {day.year}' if day else 'No informada'


def _add_months(day, months):
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    day_of_month = min(day.day, calendar.monthrange(year, month)[1])
    return date(year, month, day_of_month)


def _describe_months_days(months, days):
    parts = []
    if months:
        parts.append(f'{months} mes' if months == 1 else f'{months} meses')
    if days or not parts:
        parts.append(f'{days} día' if days == 1 else f'{days} días')
    return ' y '.join(parts)


def formatear_tiempo_ejecucion(value, start=None, end=None):
    first, last = parse_date(start), parse_date(end)
    if first and last:
        if last < first:
            raise SourceError('La fecha de finalización es anterior a la de inicio.')
        end_exclusive = last + timedelta(days=1)
        months = (end_exclusive.year - first.year) * 12 + end_exclusive.month - first.month
        anchor = _add_months(first, months)
        if anchor > end_exclusive:
            months -= 1
            anchor = _add_months(first, months)
        days = (end_exclusive - anchor).days
        return _describe_months_days(months, days)

    raw = _clean_optional(value)
    if not raw:
        return 'No informado'
    # Conserva plazos que ya estén expresados en meses o años.
    if re.search(r'\b(?:mes(?:es)?|año(?:s)?)\b', raw, flags=re.IGNORECASE):
        return raw
    match = re.search(r'(?<!\d)(\d+(?:[.,]\d+)?)', raw)
    if not match:
        return raw
    if not re.fullmatch(r'\s*\d+(?:[.,]\d+)?\s*', raw) and not re.search(
        r'd[ií]as?|unidad\s+por\s+confirmar', raw, flags=re.IGNORECASE
    ):
        return raw
    try:
        days = int(Decimal(match.group(1).replace(',', '.')))
    except InvalidOperation:
        return raw
    if days < 0:
        return raw
    years, remaining_days = divmod(days, 365)
    months, remaining_days = divmod(remaining_days, 30)
    return _describe_months_days(years * 12 + months, remaining_days)

def limpiar_nombre_archivo(value):
    value = re.sub(r'[\\/*?:"<>|\x00-\x1f]', '_', str(value))
    return re.sub(r'\s+', '_', value).strip('._ ')[:130] or 'contrato'


def agregar_parrafo(doc, value='', bold=False, size=11, align=None):
    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.space_after = Pt(5)
    if align is not None:
        paragraph.alignment = align
    run = paragraph.add_run(value)
    run.bold = bold
    run.font.name = 'Arial'
    run.font.size = Pt(size)
    return paragraph


def agregar_campo(doc, label, value):
    p = agregar_parrafo(doc)
    p.add_run(label + ': ').bold = True
    p.add_run(str(value or 'No informado'))


def hyperlink(paragraph, label, url):
    if not allowed_url(url, DOCUMENT_HOST):
        return
    relation = paragraph.part.relate_to(url, 'http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink', is_external=True)
    h = OxmlElement('w:hyperlink'); h.set(qn('r:id'), relation)
    run = OxmlElement('w:r'); prop = OxmlElement('w:rPr')
    color = OxmlElement('w:color'); color.set(qn('w:val'), '00549F'); prop.append(color)
    run.append(prop); t = OxmlElement('w:t'); t.text = label; run.append(t); h.append(run); paragraph._p.append(h)


def _load_institutional_logo():
    logo_path = Path(__file__).resolve().parent.parent / 'assets' / 'logo_atenea.png.b64'
    try:
        return base64.b64decode(logo_path.read_text(encoding='ascii').strip(), validate=True)
    except (OSError, ValueError):
        raise SourceError('No se encontró el logo institucional en assets/logo_atenea.png.b64.') from None


def _clean_optional(value):
    value = str(value or '').strip()
    return '' if value.casefold() in {'nan', 'none', 'null', 'nat', 'no definido', 'no informado'} else value


def _modification_details(fields):
    marker = unicodedata.normalize('NFKD', _clean_optional(fields.get('modificado_inferido')))
    marker = ''.join(char for char in marker if not unicodedata.combining(char))
    marker = re.sub(r'[^A-Z0-9]', '', marker.upper())
    if marker != '1SI':
        return False, ''

    kind = _clean_optional(fields.get('tipo_modificacion')).rstrip(' .')
    observations = _clean_optional(fields.get('observaciones_inferido'))
    if kind and observations:
        return True, f'{kind}. {observations}'
    if kind:
        return True, f'{kind}.'
    return True, observations


def agregar_alerta_modificacion(paragraph, modification_text):
    text = str(modification_text or '').strip()
    if text:
        if text[-1] not in '.!?':
            text += '.'
        detail = paragraph.add_run(text + ' ')
        detail.font.color.rgb = RGBColor(255, 0, 0)
        detail.font.highlight_color = WD_COLOR_INDEX.YELLOW

    prefix = paragraph.add_run(
        'ESTE CONTRATO TIENE UNA MODIFICACIÓN POR TANTO '
    )
    prefix.font.color.rgb = RGBColor(255, 0, 0)
    prefix.font.highlight_color = WD_COLOR_INDEX.YELLOW

    emphasis = paragraph.add_run('REQUIERE REVISIÓN MANUAL ESPECIAL')
    emphasis.bold = True
    emphasis.font.color.rgb = RGBColor(255, 0, 0)
    emphasis.font.highlight_color = WD_COLOR_INDEX.YELLOW

    ending = paragraph.add_run('.')
    ending.font.color.rgb = RGBColor(255, 0, 0)
    ending.font.highlight_color = WD_COLOR_INDEX.YELLOW

def build_combined_certificate(entries, issued_on: date, signer='', role=''):
    """Genera un único certificado con los contratos de una misma persona."""
    entries = list(entries or [])
    if not entries:
        raise SourceError('No hay contratos para incluir en el certificado.')

    first_fields = entries[0]['fields']
    person = str(first_fields.get('contratista', '')).strip()
    document = valor_documento_texto(first_fields.get('documento', ''))
    if not person or not document:
        raise SourceError('La base no contiene el nombre o la identificación del contratista.')

    document_key = re.sub(r'[^0-9]', '', document)
    for entry in entries:
        fields = entry['fields']
        if not all(str(fields.get(key, '')).strip() for key in ('referencia', 'contratista', 'documento', 'objeto')):
            raise SourceError('Uno de los contratos no tiene referencia, contratista, identificación u objeto completo.')
        if re.sub(r'[^0-9]', '', valor_documento_texto(fields.get('documento', ''))) != document_key:
            raise SourceError('Los contratos seleccionados no corresponden a la misma identificación.')
        if not entry.get('obligations'):
            raise SourceError(f"El contrato {fields.get('referencia', '')} no tiene obligaciones. Completa las obligaciones antes de generar.")

    issued_on = issued_on or datetime.now(ZoneInfo('America/Bogota')).date()
    signer = str(signer or '').strip() or 'CAMILO CARDOZO CRUZ'
    role = str(role or '').strip() or 'Subgerente de Gestión Administrativa'

    doc = Document()
    normal = doc.styles['Normal']; normal.font.name = 'Arial'; normal.font.size = Pt(11)
    section = doc.sections[0]
    section.top_margin = Inches(1.35)
    section.bottom_margin = Inches(0.7)
    section.left_margin = section.right_margin = Inches(0.8)
    section.page_width = Inches(8.5); section.page_height = Inches(11)
    section.header_distance = Inches(0.22)
    header = section.header
    logo_paragraph = header.paragraphs[0]
    logo_paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    try:
        logo_paragraph.add_run().add_picture(io.BytesIO(_load_institutional_logo()), width=Inches(2.45))
    except Exception:
        raise SourceError('No fue posible insertar el logo institucional del repositorio.') from None
    logo_paragraph.add_run().add_break()
    draft_run = logo_paragraph.add_run('BORRADOR PARA REVISIÓN Y FIRMA')
    draft_run.font.name = 'Arial'; draft_run.font.size = Pt(8)

    agregar_parrafo(doc, 'LA SUBGERENCIA DE GESTIÓN ADMINISTRATIVA DE LA AGENCIA DISTRITAL PARA LA\n'
                     'EDUCACIÓN SUPERIOR, LA CIENCIA Y LA TECNOLOGÍA - ATENEA', True,
                     align=WD_ALIGN_PARAGRAPH.CENTER)
    agregar_parrafo(doc, 'CERTIFICA QUE:', True, align=WD_ALIGN_PARAGRAPH.CENTER)
    tipo = str(first_fields.get('tipo_documento') or 'documento de identificación').strip()
    intro = (f'Revisados los registros de contratación, se encontró que {person.upper()}, '
             f'con identificación {tipo} No. {document}, suscribió con la Agencia Distrital para la '
             'Educación Superior, la Ciencia y la Tecnología - ATENEA, en calidad de contratista, '
             'los siguientes contratos:')
    agregar_parrafo(doc, intro, align=WD_ALIGN_PARAGRAPH.JUSTIFY)

    for entry in entries:
        fields = entry['fields']
        agregar_parrafo(doc, 'CONTRATO No. ' + str(fields['referencia']), True,
                        align=WD_ALIGN_PARAGRAPH.CENTER)
        for label, value in [('Objeto', fields.get('objeto')),
                             ('Valor total', formatear_valor_pesos(fields.get('valor'))),
                             ('Fecha de inicio', formatear_fecha_larga(fields.get('inicio'))),
                             ('Fecha de finalización', formatear_fecha_larga(fields.get('fin'))),
                             ('Tiempo de ejecución', formatear_tiempo_ejecucion(fields.get('plazo'), fields.get('inicio'), fields.get('fin')))]:
            agregar_campo(doc, label, value)

        modification_applies, modification_text = _modification_details(fields)
        if modification_applies:
            paragraph = agregar_parrafo(doc)
            paragraph.add_run('Modificación: ').bold = True
            agregar_alerta_modificacion(paragraph, modification_text)
        agregar_campo(doc, 'Estado reportado', fields.get('estado'))
        agregar_parrafo(doc, 'Obligaciones específicas del contratista:', True)
        for index, obligation in enumerate(entry['obligations'], 1):
            p = agregar_parrafo(doc, f'{index}. {str(obligation).strip()}', size=10.5,
                                align=WD_ALIGN_PARAGRAPH.JUSTIFY)
            p.paragraph_format.space_after = Pt(4)

    agregar_parrafo(doc, f'Bogotá D. C., {issued_on.day} de {MONTHS[issued_on.month-1]} de {issued_on.year}.')
    agregar_parrafo(doc, 'Cordialmente,')
    agregar_parrafo(doc, '\n')
    agregar_parrafo(doc, signer.upper(), True)
    agregar_parrafo(doc, role)
    agregar_parrafo(doc, 'Proyectó: ____________________    Revisó: ____________________', size=8)
    p = agregar_parrafo(doc, 'Documento generado mediante consulta de la base contractual y extracción automatizada. '
                       'Su contenido requiere revisión contra las fuentes oficiales y firma del funcionario competente.', size=9)
    for r in p.runs:
        r.font.color.rgb = RGBColor.from_string('555555')
    footer = section.footer.paragraphs[0]
    footer.text = 'Cr 10 # 28-49. Torre A, piso 26.\nBogotá D. C. Colombia\n(601) 666 0006\nwww.agenciaatenea.gov.co'
    for run in footer.runs:
        run.font.name = 'Arial'; run.font.size = Pt(8)
    output = io.BytesIO(); doc.save(output)
    return output.getvalue()


def build_certificate(fields, obligations, issued_on: date, signer='', role='', source_name='', source_url=''):
    for key, label in [('referencia', 'número del contrato'), ('contratista', 'nombre del contratista'),
                       ('documento', 'identificación'), ('objeto', 'objeto')]:
        if not str(fields.get(key, '')).strip():
            raise SourceError('Complete el campo ' + label + '.')
    if not obligations or not all(str(o).strip() for o in obligations):
        raise SourceError('Incluya las obligaciones específicas antes de generar el certificado.')
    first, last = parse_date(fields.get('inicio')), parse_date(fields.get('fin'))
    if first and last and last < first:
        raise SourceError('La fecha de finalización es anterior a la de inicio.')
    issued_on = issued_on or datetime.now(ZoneInfo('America/Bogota')).date()
    signer = str(signer or '').strip() or 'CAMILO CARDOZO CRUZ'
    role = str(role or '').strip() or 'Subgerente de Gestión Administrativa'
    modification_applies, modification_text = _modification_details(fields)
    money = formatear_valor_pesos(fields.get('valor'))
    doc = Document()
    normal = doc.styles['Normal']; normal.font.name = 'Arial'; normal.font.size = Pt(11)
    section = doc.sections[0]
    section.top_margin = Inches(1.35)
    section.bottom_margin = Inches(0.7)
    section.left_margin = section.right_margin = Inches(0.8)
    section.page_width = Inches(8.5); section.page_height = Inches(11)
    section.header_distance = Inches(0.22)
    header = section.header
    logo_paragraph = header.paragraphs[0]
    logo_paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    try:
        logo_paragraph.add_run().add_picture(io.BytesIO(_load_institutional_logo()), width=Inches(2.45))
    except Exception:
        raise SourceError('No fue posible insertar el logo institucional del repositorio.') from None
    logo_paragraph.add_run().add_break()
    draft_run = logo_paragraph.add_run('BORRADOR PARA REVISIÓN Y FIRMA')
    draft_run.font.name = 'Arial'; draft_run.font.size = Pt(8)
    agregar_parrafo(doc, 'LA SUBGERENCIA DE GESTIÓN ADMINISTRATIVA DE LA AGENCIA DISTRITAL PARA LA\n'
                     'EDUCACIÓN SUPERIOR, LA CIENCIA Y LA TECNOLOGÍA - ATENEA', True, align=WD_ALIGN_PARAGRAPH.CENTER)
    agregar_parrafo(doc, 'CERTIFICA QUE:', True, align=WD_ALIGN_PARAGRAPH.CENTER)
    tipo = str(fields.get('tipo_documento') or 'documento de identificación').strip()
    intro = (f'Revisados los registros de contratación, se encontró que {fields["contratista"].upper()}, '
             f'con identificación {tipo} No. {valor_documento_texto(fields["documento"])}, '
             'suscribió con la Agencia Distrital para la Educación Superior, la Ciencia y la Tecnología '
             '- ATENEA, en calidad de contratista, el siguiente contrato:')
    agregar_parrafo(doc, intro, align=WD_ALIGN_PARAGRAPH.JUSTIFY)
    agregar_parrafo(doc, 'CONTRATO No. ' + fields['referencia'], True, align=WD_ALIGN_PARAGRAPH.CENTER)
    for label, value in [('Objeto', fields['objeto']), ('Valor total', money),
                         ('Fecha de inicio', formatear_fecha_larga(fields.get('inicio'))),
                         ('Fecha de finalización', formatear_fecha_larga(fields.get('fin'))),
                         ('Tiempo de ejecución', formatear_tiempo_ejecucion(fields.get('plazo'), fields.get('inicio'), fields.get('fin')))]:
        agregar_campo(doc, label, value)
    if modification_applies:
        paragraph = agregar_parrafo(doc)
        paragraph.add_run('Modificación: ').bold = True
        agregar_alerta_modificacion(paragraph, modification_text)
    agregar_campo(doc, 'Estado reportado', fields.get('estado'))
    agregar_parrafo(doc, 'Obligaciones específicas del contratista:', True)
    for index, obligation in enumerate(obligations, 1):
        p = agregar_parrafo(doc, f'{index}. {obligation.strip()}', size=10.5, align=WD_ALIGN_PARAGRAPH.JUSTIFY)
        p.paragraph_format.space_after = Pt(4)
    if source_name:
        agregar_parrafo(doc, 'Fuente de las obligaciones: ' + source_name, size=9)
    if source_url:
        hyperlink(agregar_parrafo(doc, size=9), 'Consultar documento de origen en SECOP II', source_url)
    agregar_parrafo(doc, f'Bogotá D. C., {issued_on.day} de {MONTHS[issued_on.month-1]} de {issued_on.year}.')
    agregar_parrafo(doc, 'Cordialmente,')
    agregar_parrafo(doc, '\n')
    agregar_parrafo(doc, signer.upper(), True)
    agregar_parrafo(doc, role)
    agregar_parrafo(doc, 'Proyectó: ____________________    Revisó: ____________________', size=8)
    p = agregar_parrafo(doc, 'Documento generado mediante consulta de la base contractual y extracción automatizada. '
                       'Su contenido requiere revisión contra las fuentes oficiales y firma del funcionario competente.', size=9)
    for r in p.runs:
        r.font.color.rgb = RGBColor.from_string('555555')
    hyperlink(agregar_parrafo(doc, size=9), 'Consultar proceso en SECOP II', fields.get('url', ''))
    footer = section.footer.paragraphs[0]
    footer.text = 'Cr 10 # 28-49. Torre A, piso 26.\nBogotá D. C. Colombia\n(601) 666 0006\nwww.agenciaatenea.gov.co'
    for run in footer.runs:
        run.font.name = 'Arial'; run.font.size = Pt(8)
    output = io.BytesIO(); doc.save(output)
    return output.getvalue()
