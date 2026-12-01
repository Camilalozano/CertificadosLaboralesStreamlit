"""Generación masiva de borradores de certificados desde la base maestra."""
import csv
import io
import re
import zipfile
from collections import defaultdict

from .certificate import build_certificate, limpiar_nombre_archivo
from .contracts import contract_year, fold, reference_key, search, text
from .network import SourceError
from .obligations import from_text


def _is_contratante(contract):
    return fold(contract.fields.get('rol_atenea', '')) == 'CONTRATANTE'


def _require_role_column(catalog):
    if not catalog.contracts or not any(
        re.sub(r'[^A-Z0-9]', '', fold(column)).startswith('ROLATENEA')
        for column in catalog.contracts[0].raw
    ):
        raise SourceError('La base consultada no contiene la columna rol_atenea; no se pueden filtrar consultas masivas.')

MAX_BULK_ZIP_BYTES = 100 * 1024 * 1024


def _deduplicate_exact(contracts):
    """Elimina filas que producirían el mismo certificado, sin elegir entre datos distintos."""
    seen = set()
    selected = []
    removed = 0
    for contract in contracts:
        signature = (
            reference_key(contract.fields.get('referencia', '')),
            text(contract.fields.get('id_contrato')),
            tuple(sorted(contract.fields.items())),
        )
        if signature in seen:
            removed += 1
            continue
        seen.add(signature)
        selected.append(contract)
    return selected, removed


def _classify_annual_contracts(annual):
    unique, removed = _deduplicate_exact(annual)
    groups = defaultdict(list)
    for contract in unique:
        key = reference_key(contract.fields.get('referencia', '')) or contract.key
        groups[key].append(contract)

    candidates, conflicts = [], []
    for group in groups.values():
        if len(group) == 1:
            candidates.extend(group)
        else:
            conflicts.extend(group)
    candidates.sort(key=lambda c: (reference_key(c.fields.get('referencia', '')), c.row_number))
    conflicts.sort(key=lambda c: (reference_key(c.fields.get('referencia', '')), c.row_number))
    return candidates, conflicts, removed


def contracts_for_year(catalog, year=2026):
    """Devuelve contratos elegibles por año de referencia y rol Contratante."""
    _require_role_column(catalog)
    annual = [c for c in catalog.contracts
              if contract_year(c)[0] == year and _is_contratante(c)]
    return _classify_annual_contracts(annual)


def _inferred_year_is(contract, year):
    value = text(contract.raw.get('año_inferido'))
    match = re.fullmatch(r'(20\d{2})(?:\.0+)?', value)
    return bool(match and int(match.group(1)) == year)


def _is_unmodified(contract):
    value = re.sub(r'[^A-Z0-9]+', ' ', fold(contract.raw.get('modificado_inferido'))).strip()
    return value in {'NO', '2 NO'}


def contracts_for_year_without_modifications(catalog, year=2026):
    """Filtra por año_inferido, modificado_inferido=No y rol Contratante."""
    _require_role_column(catalog)
    annual = [c for c in catalog.contracts
              if _inferred_year_is(c, year)
              and _is_unmodified(c)
              and _is_contratante(c)]
    return _classify_annual_contracts(annual)
def _digits(value):
    value = re.sub(r'\.0+$', '', text(value))
    return ''.join(char for char in value if char.isdigit())


def find_bulk_matches(catalog, identifier_type, input_text):
    """Resuelve líneas de contratos, cédulas o nombres para rol Contratante."""
    _require_role_column(catalog)
    queries = list(dict.fromkeys(line.strip() for line in str(input_text or '').splitlines() if line.strip()))
    matches, resolutions, unmatched = [], [], []
    for query in queries:
        if identifier_type == 'Número de contrato':
            found = [c for c in search(catalog, query, 'Número del contrato') if _is_contratante(c)]
        elif identifier_type == 'Cédula':
            wanted = _digits(query)
            found = ([c for c in catalog.contracts
                      if wanted and _digits(c.fields.get('documento', '')) == wanted and _is_contratante(c)])
        elif identifier_type == 'Nombre':
            tokens = set(re.findall(r'\w+', fold(query)))
            found = ([c for c in catalog.contracts
                      if tokens and tokens.issubset(set(re.findall(r'\w+', fold(c.fields.get('contratista', '')))))
                      and _is_contratante(c)])
        else:
            raise SourceError('Selecciona número de contrato, cédula o nombre.')
        resolutions.append({'criterio': query, 'coincidencias': len(found)})
        if found:
            matches.extend(found)
        else:
            unmatched.append(query)

    unique, removed = _deduplicate_exact(matches)
    unique.sort(key=lambda c: (reference_key(c.fields.get('referencia', '')), c.row_number))
    return unique, resolutions, unmatched, removed


def has_obligations(contract):
    return from_text(contract.fields.get('obligaciones', '')) is not None


def _report_row(contract, status, detail=''):
    fields = contract.fields
    return {
        'estado': status,
        'numero_contrato': fields.get('referencia', ''),
        'contratista': fields.get('contratista', ''),
        'identificacion': fields.get('documento', ''),
        'fila_csv': contract.row_number,
        'detalle': detail,
    }


def build_bulk_archive(contracts, issued_on, signer='', role='',
                       pre_skipped=None, progress_callback=None):
    """Genera los Word válidos y un resumen CSV dentro de un ZIP."""
    contracts = list(contracts)
    pre_skipped = list(pre_skipped or [])
    if not contracts and not pre_skipped:
        raise SourceError('No hay contratos seleccionados para generar certificados.')

    output = io.BytesIO()
    report = [_report_row(contract, 'Omitido', reason) for contract, reason in pre_skipped]
    generated = 0
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for index, contract in enumerate(contracts, 1):
            fields = contract.fields
            extraction = from_text(fields.get('obligaciones', ''))
            if extraction is None:
                report.append(_report_row(contract, 'Omitido', 'La columna obligaciones_específicas está vacía.'))
            else:
                try:
                    docx = build_certificate(
                        fields,
                        [item['texto'] for item in extraction.obligations],
                        issued_on,
                        signer,
                        role,
                        'Base maestra: obligaciones_específicas',
                        '',
                    )
                except SourceError as error:
                    report.append(_report_row(contract, 'Omitido', str(error)))
                except Exception as error:
                    report.append(_report_row(contract, 'Omitido', f'Error de generación: {type(error).__name__}'))
                else:
                    reference = limpiar_nombre_archivo(fields.get('referencia') or f'fila_{contract.row_number}')
                    filename = f'certificados/Certificado_{reference}_{index:04d}.docx'
                    archive.writestr(filename, docx)
                    generated += 1
                    report.append(_report_row(contract, 'Generado', filename))
                    if output.tell() > MAX_BULK_ZIP_BYTES:
                        raise SourceError('El ZIP supera el límite de 100 MB. Reduce el grupo de contratos y genera varios ZIP.')

            if progress_callback:
                progress_callback(index, len(contracts))

        stream = io.StringIO(newline='')
        columns = ['estado', 'numero_contrato', 'contratista', 'identificacion', 'fila_csv', 'detalle']
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(report)
        archive.writestr('resultado_generacion.csv', '\ufeff' + stream.getvalue())

    if output.tell() > MAX_BULK_ZIP_BYTES:
        raise SourceError('El ZIP supera el límite de 100 MB. Reduce el grupo de contratos y genera varios ZIP.')
    return output.getvalue(), generated, len(report) - generated
