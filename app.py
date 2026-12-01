"""Interfaz Streamlit de búsqueda, revisión y descarga de certificados ATENEA."""
import hashlib
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo
import streamlit as st
from src.contracts import parse_csv, search, text, contract_year
from src.documents import document_url, ranked_sources, source_label, expected_source, document_kind, lookup_documents, resolve_process
from src.secop_archive import build_archive
from src.network import SourceError, download_oracle, allowed_url, DOCUMENT_HOST, DOCUMENT_DATASETS
from src.obligations import extract
from src.certificate import build_certificate, build_combined_certificate, limpiar_nombre_archivo
from src.workflow import prepare, fingerprint, audit, extract_document
from src.bulk import contracts_for_year, contracts_for_year_without_modifications, find_bulk_matches, build_bulk_archive, has_obligations
from src.obligations import from_text


def setting(key, default=''):
    try:
        return str(st.secrets.get(key, os.environ.get(key, default)))
    except (FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        return os.environ.get(key, default)


@st.cache_data(ttl=3600, max_entries=4, show_spinner=False)
def catalog_from_csv(_data, content_hash):
    # The digest is the cache key; the remote CSV is downloaded before this function is called.
    return parse_csv(_data)


def oracle_catalog(par_url):
    data = download_oracle(par_url)
    return catalog_from_csv(data, hashlib.sha256(data).hexdigest())


def uploaded_catalog(data):
    return catalog_from_csv(data, hashlib.sha256(data).hexdigest())


def reset_result():
    for key in ('results', 'catalog', 'catalog_loaded_at', 'catalog_loaded_source', 'selected_key', 'selected_rule', 'prepared', 'output', 'output_state', 'combined_output', 'combined_output_signature', 'extraction_token', 'secop', 'secop_zip', 'show_inventory'):
        st.session_state.pop(key, None)


def apply_extraction(prepared, pdf, name, year, url='', document=None):
    kind = document_kind(name)
    if kind and kind != expected_source(year):
        raise SourceError(f'Para el año {year}, cargue {source_label(year)}.')
    extraction = extract(pdf)
    return {**prepared, 'extraction': extraction, 'pdf': pdf,
            'document': document or {'nombre_archivo': name, 'url_descarga_documento': url}}


def _load_bulk_catalog(upload_data, par_url):
    if upload_data:
        return uploaded_catalog(upload_data)
    return oracle_catalog(par_url)


def _show_bulk_archive(mode):
    output = st.session_state.get('bulk_output')
    if not output or output.get('mode') != mode:
        return
    st.success(f"ZIP preparado: {output['generated']} certificados generados y {output['skipped']} registros omitidos.")
    st.download_button(
        'Descargar ZIP de certificados',
        output['data'],
        output['filename'],
        'application/zip',
        key='download_bulk_' + mode,
        on_click='ignore',
    )


def _generate_bulk(mode, contracts, issued, signer, role, pre_skipped=None):
    progress = st.progress(0, text='Preparando los certificados…')

    def update_progress(completed, total):
        fraction = completed / total if total else 1.0
        progress.progress(fraction, text=f'Generando certificados: {completed} de {total}')

    try:
        data, generated, skipped = build_bulk_archive(
            contracts, issued, signer, role, pre_skipped=pre_skipped,
            progress_callback=update_progress,
        )
        if mode.startswith('year_'):
            suffix = mode[len('year_'):]
        else:
            suffix = {'2026': '2026', '2026_no_modifications': '2026_sin_modificaciones'}.get(mode, 'seleccionados')
        filename = f'Certificados_ATENEA_{suffix}_{issued:%Y%m%d}.zip'
        st.session_state['bulk_output'] = {
            'mode': mode, 'data': data, 'filename': filename,
            'generated': generated, 'skipped': skipped,
        }
        if generated == 0:
            st.warning('No se generaron certificados; el ZIP contiene el resultado de revisión.')
    except SourceError as error:
        st.error(str(error))


def _contract_preview(contracts):
    return [{
        'Contrato': c.fields.get('referencia', ''),
        'Contratista': c.fields.get('contratista', ''),
        'Identificación': c.fields.get('documento', ''),
        'Año': contract_year(c)[0] or '',
        'Estado reportado': c.fields.get('estado', ''),
        'Fila de la base': c.row_number,
        'Obligaciones': 'Disponibles' if has_obligations(c) else 'Vacías',
    } for c in contracts]


def render_combined_certificate(contracts, issued, signer, role, context):
    st.subheader('Certificado individual de todos los contratos')
    st.caption('Se incluirán en un solo Word todos los contratos encontrados para la cédula. Revisa las obligaciones de cada uno antes de generar.')
    st.dataframe(_contract_preview(contracts), hide_index=True)

    catalog = st.session_state.get('catalog')
    token = fingerprint([context, catalog.sha256 if catalog else '', [c.key for c in contracts]])
    entries = []
    missing = []
    for index, contract in enumerate(contracts):
        fields = dict(contract.fields)
        extraction = from_text(fields.get('obligaciones', ''))
        initial = '\n'.join(item['texto'] for item in extraction.obligations) if extraction else ''
        with st.expander(f"{fields.get('referencia', 'Contrato')} · {fields.get('objeto', '')[:90]}"):
            st.write(fields.get('objeto', 'Objeto no informado'))
            st.caption(f"Valor: {fields.get('valor', 'No informado')} · Inicio: {fields.get('inicio', 'No informado')} · Fin: {fields.get('fin', 'No informado')} · Plazo: {fields.get('plazo', 'No informado')}")
            raw_obligations = st.text_area(
                'Obligaciones específicas (una por línea)',
                value=initial,
                height=180,
                key=f'combined_obligations_{token}_{index}',
            )
        obligations = [re.sub(r'^\d+[.)]\s+', '', line.strip())
                       for line in raw_obligations.splitlines() if line.strip()]
        if not obligations:
            missing.append(fields.get('referencia', f'fila {contract.row_number}'))
        entries.append({'fields': fields, 'obligations': obligations})

    output_signature = fingerprint([
        token,
        [{'fields': entry['fields'], 'obligations': entry['obligations']} for entry in entries],
        str(issued), signer, role,
    ])
    if st.session_state.get('combined_output_signature') != output_signature:
        st.session_state.pop('combined_output', None)

    if missing:
        st.warning('Faltan obligaciones para: ' + ', '.join(missing) + '. Completa el campo de cada contrato para generar el certificado con todos los contratos.')
    if st.button('Generar certificado consolidado Word', type='primary',
                 key='generate_combined', disabled=bool(missing)):
        try:
            content = build_combined_certificate(entries, issued, signer, role)
            document_number = re.sub(r'[^0-9]', '', text(contracts[0].fields.get('documento', '')))
            st.session_state['combined_output'] = {
                'docx': content,
                'filename': 'Certificado_Todos_los_contratos_' + limpiar_nombre_archivo(document_number) + '.docx',
            }
            st.session_state['combined_output_signature'] = output_signature
        except SourceError as error:
            st.error(str(error))
    output = st.session_state.get('combined_output')
    if output and st.session_state.get('combined_output_signature') == output_signature:
        st.success(f"Certificado consolidado preparado con {len(contracts)} contratos.")
        st.download_button(
            'Descargar certificado consolidado Word',
            output['docx'],
            output['filename'],
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            type='primary',
            key='download_combined_certificate',
        )


def render_bulk(issued, signer, role, upload_data, par_url):
    st.subheader('Descargas masivas de certificados')
    st.caption('Los certificados se generan desde la base maestra y se entregan en un ZIP.')
    st.caption('En las consultas masivas solo se incluyen registros con rol_atenea = Contratante.')
    if not upload_data and not par_url:
        st.info('Configura ORACLE_PAR_URL en los secretos de Streamlit para cargar la base maestra.')
        return

    option = st.radio(
        'Opción de descarga',
        ['Todos los contratos de 2026', 'Contratos 2026 sin modificaciones', 'Todos los contratos por año', 'Por números, cédulas o nombres'],
        horizontal=True,
        key='bulk_option',
    )

    if option in ('Todos los contratos de 2026', 'Contratos 2026 sin modificaciones', 'Todos los contratos por año'):
        no_modifications = option == 'Contratos 2026 sin modificaciones'
        selected_year_mode = option == 'Todos los contratos por año'
        if selected_year_mode:
            current_year = datetime.now(ZoneInfo('America/Bogota')).year
            available_years = list(range(2003, current_year + 1))
            selected_year = st.selectbox(
                'Selecciona el año de los contratos',
                available_years,
                index=len(available_years) - 1,
                key='bulk_selected_contract_year',
            )
            mode = f'year_{selected_year}'
        else:
            selected_year = 2026
            mode = '2026_no_modifications' if no_modifications else '2026'
        candidates_key = f'bulk_candidates_{mode}'
        conflicts_key = f'bulk_conflicts_{mode}'
        removed_key = f'bulk_removed_{mode}'
        loaded_at_key = f'bulk_loaded_{mode}_at'
        loaded_source_key = f'bulk_loaded_{mode}_source'
        if no_modifications:
            load_button = 'Cargar contratos 2026 sin modificaciones'
            title = 'Contratos 2026 sin modificaciones'
        else:
            load_button = f'Cargar contratos {selected_year}'
            title = f'contratos de {selected_year}'

        if st.button(load_button, type='primary', key='bulk_load_' + mode):
            st.session_state.pop('bulk_output', None)
            try:
                with st.spinner(f'Descargando la base maestra y filtrando {title}…'):
                    catalog = _load_bulk_catalog(upload_data, par_url)
                    if no_modifications:
                        candidates, conflicts, removed = contracts_for_year_without_modifications(catalog, 2026)
                    else:
                        candidates, conflicts, removed = contracts_for_year(catalog, selected_year)
                st.session_state[candidates_key] = candidates
                st.session_state[conflicts_key] = conflicts
                st.session_state[removed_key] = removed
                st.session_state[loaded_at_key] = datetime.now(ZoneInfo('America/Bogota'))
                st.session_state[loaded_source_key] = 'CSV alternativo' if upload_data else 'Base maestra'
            except SourceError as error:
                st.error(str(error))
                return

        candidates = st.session_state.get(candidates_key)
        if candidates is None:
            return
        conflicts = st.session_state.get(conflicts_key, [])
        removed = st.session_state.get(removed_key, 0)
        loaded_at = st.session_state.get(loaded_at_key)
        source = st.session_state.get(loaded_source_key, 'Base maestra')
        st.caption(f'{source} consultada el {loaded_at:%d/%m/%Y a las %H:%M:%S} (hora de Bogotá).')
        missing = sum(not has_obligations(c) for c in candidates)
        if no_modifications:
            metric_label = 'Contratos 2026 sin modificaciones identificados'
        else:
            metric_label = f'Contratos {selected_year} identificados sin duplicados idénticos'
        st.metric(metric_label, len(candidates))
        st.caption(f'{missing} sin obligaciones en la base; {len(conflicts)} filas con referencias contradictorias se omiten; {removed} duplicados idénticos consolidados.')
        if no_modifications:
            st.caption('Filtro aplicado: año_inferido = 2026, modificado_inferido = No y rol_atenea = Contratante.')
        else:
            st.caption('Se incluyen los estados reportados en la base, sin filtrar por estado. Los certificados quedan como borradores para revisión y firma.')
        if not candidates and not conflicts:
            if no_modifications:
                st.warning('La base no devolvió contratos con año_inferido = 2026, modificado_inferido = No y rol_atenea = Contratante.')
            else:
                st.warning(f'La base no devolvió contratos de {selected_year} con rol_atenea = Contratante.')
        if candidates:
            st.dataframe(_contract_preview(candidates[:20]), hide_index=True)
            if len(candidates) > 20:
                st.caption('La tabla muestra los primeros 20; el ZIP procesa todos los contratos identificados.')
        if conflicts:
            with st.expander('Revisar referencias con datos contradictorios'):
                st.dataframe(_contract_preview(conflicts[:100]), hide_index=True)
                if len(conflicts) > 100:
                    st.caption(f'Se muestran 100 de {len(conflicts)} filas contradictorias; ninguna se incluirá automáticamente.')
        if no_modifications:
            generate_label = 'Generar ZIP de certificados 2026 sin modificaciones'
        else:
            generate_label = f'Generar ZIP de certificados {selected_year}'
        if st.button(generate_label, type='primary', key='bulk_generate_' + mode,
                     disabled=not candidates and not conflicts):
            pre_skipped = [(c, 'Referencia repetida con datos contractuales distintos; requiere revisión.')
                           for c in conflicts]
            _generate_bulk(mode, candidates, issued, signer, role, pre_skipped=pre_skipped)
        _show_bulk_archive(mode)
        return
    identifier_type = st.radio(
        'Buscar cada línea por',
        ['Número de contrato', 'Cédula', 'Nombre'],
        horizontal=True,
        key='bulk_identifier_type',
    )
    input_text = st.text_area(
        'Contratos, cédulas o nombres (uno por línea)',
        height=140,
        placeholder='ATENEA-123-2026\n1234567890\nNombre Apellido',
        key='bulk_query_text',
    )
    query_signature = hashlib.sha256(
        (identifier_type + '\n' + input_text + '\n' +
         (hashlib.sha256(upload_data).hexdigest() if upload_data else par_url)).encode('utf-8')
    ).hexdigest()[:12]

    if st.button('Buscar coincidencias', type='primary', key='bulk_search'):
        st.session_state.pop('bulk_output', None)
        try:
            with st.spinner('Descargando la base maestra y resolviendo los criterios…'):
                catalog = _load_bulk_catalog(upload_data, par_url)
                matches, resolutions, unmatched, removed = find_bulk_matches(catalog, identifier_type, input_text)
            st.session_state['bulk_matches'] = matches
            st.session_state['bulk_resolutions'] = resolutions
            st.session_state['bulk_unmatched'] = unmatched
            st.session_state['bulk_removed'] = removed
            st.session_state['bulk_query_signature'] = query_signature
            st.session_state['bulk_loaded_at'] = datetime.now(ZoneInfo('America/Bogota'))
            st.session_state['bulk_loaded_source'] = 'CSV alternativo' if upload_data else 'Base maestra'
            st.session_state.pop('bulk_selected_' + query_signature, None)
        except SourceError as error:
            st.error(str(error))
            return

    if st.session_state.get('bulk_query_signature') != query_signature:
        return
    matches = st.session_state.get('bulk_matches', [])
    loaded_at = st.session_state.get('bulk_loaded_at')
    source = st.session_state.get('bulk_loaded_source', 'Base maestra')
    if loaded_at:
        st.caption(f'{source} consultada el {loaded_at:%d/%m/%Y a las %H:%M:%S} (hora de Bogotá).')
    resolutions = st.session_state.get('bulk_resolutions', [])
    if resolutions:
        st.dataframe(resolutions, hide_index=True)
    unmatched = st.session_state.get('bulk_unmatched', [])
    if unmatched:
        st.warning('Sin coincidencias: ' + ', '.join(unmatched))
    removed = st.session_state.get('bulk_removed', 0)
    if removed:
        st.caption(f'{removed} filas idénticas se consolidaron para evitar certificados duplicados.')
    if not matches:
        st.info('No se encontraron contratos con rol_atenea = Contratante para los criterios ingresados.')
        return
    if len(matches) > 1000:
        st.warning(f'Se encontraron {len(matches)} contratos. Reduce la lista o consulta por grupos de hasta 1.000 para seleccionar y descargar con seguridad.')
        return

    st.caption(f'{len(matches)} contrato(s) encontrados. Revisa la lista y desmarca los que no quieras incluir.')
    st.dataframe(_contract_preview(matches[:20]), hide_index=True)
    if len(matches) > 20:
        st.caption('La tabla muestra los primeros 20; puedes revisar el conjunto completo en la selección.')
    option_labels = {
        c.key: f"{c.fields.get('referencia', '')} · {c.fields.get('contratista', '')} · ID {c.fields.get('id_contrato', '')} · fila {c.row_number}"
        for c in matches
    }
    selection_key = 'bulk_selected_' + query_signature
    selected_keys = st.multiselect(
        'Contratos a incluir en el ZIP',
        options=list(option_labels),
        default=list(option_labels),
        format_func=lambda key: option_labels.get(key, key),
        key=selection_key,
    )
    selected = [c for c in matches if c.key in set(selected_keys)]
    if st.button('Generar ZIP de certificados seleccionados', type='primary', key='bulk_generate_selected',
                 disabled=not selected):
        _generate_bulk('selected', selected, issued, signer, role)
    _show_bulk_archive('selected')


def main():
    st.set_page_config(page_title='Certificaciones contractuales · ATENEA', page_icon='📄', layout='wide')
    st.title('Certificaciones laborales y contractuales')
    st.caption('ATENEA · Busca el contrato, revisa las obligaciones y descarga el documento Word.')
    with st.sidebar:
        st.header('Fuente de información')
        st.caption('La consulta usa la base maestra contractual. Las obligaciones específicas se toman de su columna consolidada.')
        with st.expander('Configurar o actualizar la conexión'):
            par_url = st.text_input('URL de la base maestra', value=setting('ORACLE_PAR_URL') or setting('SECOP_CSV_URL'), type='password', key='par_url')
            upload = st.file_uploader('CSV alternativo (opcional)', type=['csv'], key='base_csv')
            if st.button('Actualizar base', key='refresh'):
                catalog_from_csv.clear()
                reset_result()
                st.success('La próxima búsqueda descargará la base maestra nuevamente.')
        with st.expander('Datos de expedición'):
            today = datetime.now(ZoneInfo('America/Bogota')).date()
            issued = st.date_input('Fecha del documento (opcional)', value=today, key='issued_on')
            issued = issued or today
            signer = st.text_input(
                'Nombre del firmante (opcional)',
                value='CAMILO CARDOZO CRUZ',
                key='certificate_signer',
            )
            role = st.text_input(
                'Cargo (opcional)',
                value='Subgerente de Gestión Administrativa',
                key='certificate_role',
            )
        st.caption('El Word queda como borrador para revisión y firma. No se agrega una firma digital.')
    upload_data = upload.getvalue() if upload else None
    generation_mode = st.radio(
        'Modo de generación',
        ['Certificado individual', 'Descargas masivas'],
        horizontal=True,
        key='generation_mode',
    )
    if generation_mode == 'Descargas masivas':
        render_bulk(issued, signer, role, upload_data, par_url)
        return

    st.subheader('1. Buscar contrato')
    mode = st.radio(
        'Buscar por',
        ['Número del contrato', 'Cédula', 'Objeto del contrato'],
        horizontal=True,
    )
    if mode == 'Número del contrato':
        query_label = 'Número del contrato'
        query_placeholder = 'Ejemplo: ATENEA-003-2025'
    elif mode == 'Cédula':
        query_label = 'Número de cédula'
        query_placeholder = 'Ejemplo: 1.023.456.789'
    else:
        query_label = 'Objeto del contrato'
        query_placeholder = 'Ingresa palabras del objeto contractual'
    query = st.text_input(query_label, placeholder=query_placeholder)
    context = fingerprint([mode, query.strip(), hashlib.sha256(upload_data).hexdigest() if upload_data else par_url])
    if st.session_state.get('search_context') != context:
        reset_result()
        st.session_state['search_context'] = context
    if st.button('Buscar contrato', type='primary', key='search'):
        reset_result()
        if not query.strip():
            st.info('Ingresa el número del contrato o palabras de su objeto.')
            return
        if not upload_data and not par_url:
            st.info('Configura ORACLE_PAR_URL en los secretos de Streamlit o ingresa la URL en el panel lateral.')
            return
        try:
            with st.spinner('Consultando la base contractual…'):
                catalog = uploaded_catalog(upload_data) if upload_data else oracle_catalog(par_url)
                matches = search(catalog, query, mode)
            st.session_state['catalog'] = catalog
            st.session_state['results'] = matches
            st.session_state['catalog_loaded_at'] = datetime.now(ZoneInfo('America/Bogota'))
            st.session_state['catalog_loaded_source'] = 'CSV alternativo' if upload_data else 'Base maestra'
        except SourceError as e:
            st.error(str(e))
            return
    matches = st.session_state.get('results')
    if matches is None:
        return
    if not matches:
        st.info('No se encontraron coincidencias. Prueba con otra referencia o con menos palabras del objeto.')
        return
    if len(matches) > 200:
        st.info(f'Hay {len(matches)} coincidencias. Agrega palabras o el año para acotar a un máximo de 200.')
        return
    st.caption(f'{len(matches)} coincidencia(s). La selección usa el ID de contrato y la fila de la base.')
    loaded_at = st.session_state.get('catalog_loaded_at')
    if loaded_at:
        st.caption(f"{st.session_state['catalog_loaded_source']} consultado el {loaded_at:%d/%m/%Y a las %H:%M:%S} (hora de Bogotá).")
    by_key = {c.key: c for c in matches}
    all_contracts_key = '__TODOS_LOS_CONTRATOS__'
    selection_labels = {}
    if mode == 'Cédula':
        selection_labels['Todos los contratos'] = all_contracts_key
    for contract_key, matched_contract in by_key.items():
        label = (f'{matched_contract.fields["referencia"]} · {matched_contract.fields["contratista"]} · '
                 f'{matched_contract.fields["id_contrato"]} · fila {matched_contract.row_number}')
        selection_labels[label] = contract_key
    if mode == 'Cédula':
        st.caption(f'La opción «Todos los contratos» genera un único certificado con las {len(matches)} coincidencias.')
    selection_label = st.selectbox(
        'Selecciona el contrato',
        list(selection_labels),
        index=0 if len(selection_labels) == 1 else None,
        placeholder='Seleccionar una coincidencia',
        key='contract_select_v2_' + context,
    )
    if selection_label is None:
        return
    selection = selection_labels[selection_label]
    if selection == all_contracts_key:
        st.session_state['selected_key'] = selection
        render_combined_certificate(matches, issued, signer, role, context)
        return
    if st.session_state.get('selected_key') != selection:
        st.session_state.pop('combined_output', None)
        st.session_state.pop('combined_output_signature', None)
    contract = by_key[selection]
    if st.session_state.get('selected_key') != selection:
        for key in ('prepared', 'output', 'output_state', 'extraction_token', 'secop', 'secop_zip', 'show_inventory'):
            st.session_state.pop(key, None)
        st.session_state['selected_key'] = selection
    st.write(contract.fields['objeto'])
    st.subheader('Observaciones del contrato')
    observations = text(contract.raw.get('observaciones_inferido'))
    if observations:
        # Conservar el texto de la fuente sin interpretar enlaces ni formato Markdown.
        st.warning(re.sub(r'([\\`*_{}\[\]()#+\-.!|<>~$])', r'\\\1', observations))
    else:
        st.info('Sin observaciones reportadas en la base para este contrato.')
    st.caption('Fuente: observaciones_inferido de la base SECOP.')
    st.subheader('Modificación reportada')
    modification_columns = [
        ('Tipo de modificación', 'tipo_modificacion'),
        ('Identificador', 'identificador_modificacion (modificaciones)'),
        ('Estado', 'estado_modificacion (modificaciones)'),
        ('Fecha de aprobación', 'fecha_de_aprobacion (modificaciones)'),
    ]
    st.dataframe([{label: text(contract.raw.get(column)) or 'Sin información'
                   for label, column in modification_columns}], hide_index=True)
    st.caption('Datos del registro seleccionado en la base SECOP. Esta tabla no representa el historial completo de modificaciones.')
    if allowed_url(contract.fields['url'], DOCUMENT_HOST):
        st.link_button('Abrir proceso en SECOP II', contract.fields['url'])
    if st.button('Consultar proceso', key='consult_process'):
        for key in ('secop_zip', 'prepared', 'output', 'output_state', 'extraction_token'):
            st.session_state.pop(key, None)
        warnings = []
        try:
            with st.spinner('Consultando el proceso y sus documentos en SECOP…'):
                try:
                    process = resolve_process(contract)
                except SourceError as error:
                    process = None
                    warnings.append(str(error))
                rows, notices = lookup_documents(contract.fields['id_contrato'], process=process)
                st.session_state['secop'] = (rows, warnings + notices)
        except SourceError as error:
            st.session_state['secop'] = ([], warnings + [str(error)])
    secop = st.session_state.get('secop')
    if secop is not None:
        rows, warnings = secop
        st.caption(f'{len(rows)} documentos encontrados en las fuentes públicas de SECOP. La publicación en Datos Abiertos puede tener rezago.')
        for warning in warnings:
            st.warning(warning)
        if st.button('Ver inventario de documentos SECOP', key='inventory'):
            st.session_state['show_inventory'] = not st.session_state.get('show_inventory', False)
        if st.session_state.get('show_inventory'):
            st.dataframe([{'Archivo': r.get('nombre_archivo', ''), 'Tipo': r.get('extensi_n', ''),
                           'Fecha': r.get('fecha_carga', ''), 'ID': r.get('id_documento', ''),
                           'Proceso': r.get('proceso', ''), 'Asociación': r.get('_asociacion', ''),
                           'Fuente': DOCUMENT_DATASETS.get(r.get('_dataset'), ''), 'Descarga': document_url(r)}
                          for r in rows], hide_index=True)
        if st.button('Descargar todos los documentos de SECOP', key='archive', disabled=not rows):
            try:
                with st.spinner('Descargando archivos y preparando el inventario…'):
                    st.session_state['secop_zip'] = build_archive(rows, contract.fields['referencia'])
            except SourceError as error:
                st.error(str(error))
        bundle = st.session_state.get('secop_zip')
        if bundle:
            name, data, inventory = bundle
            failed = sum(item['estado'] != 'Descargado' for item in inventory)
            if failed:
                st.warning(f'{failed} archivos no se pudieron descargar. El inventario dentro del ZIP detalla cada resultado.')
            st.download_button('Guardar ZIP de documentos SECOP', data, name, 'application/zip')
    year, year_origin = contract_year(contract)
    if year is None:
        year = st.number_input('Año del contrato (confirma para elegir el documento)', min_value=2000,
                               max_value=2100, value=None, step=1, key='year_' + selection)
        year_origin = 'confirmado por el usuario'
    rule_context = (selection, year)
    if st.session_state.get('selected_rule') != rule_context:
        for key in ('prepared', 'output', 'output_state', 'extraction_token'):
            st.session_state.pop(key, None)
        st.session_state['selected_rule'] = rule_context
    source_label_text = source_label(year) if year is not None else 'minuta o estudio previo'
    if year is None:
        st.info('No se identificó el año del contrato. Las obligaciones se cargarán desde la base maestra; confirma el año solo si necesitas consultar un PDF de SECOP.')
    else:
        st.info(f'Las obligaciones se cargan de la columna obligaciones_específicas de la base maestra. Año del contrato: {year} ({year_origin}).')
    if st.button('Cargar obligaciones de la base maestra', type='primary', key='prepare'):
        st.session_state.pop('output', None)
        st.session_state.pop('output_state', None)
        try:
            with st.spinner('Cargando las obligaciones consolidadas de la base maestra…'):
                options = {'documents': secop} if secop is not None else {}
                st.session_state['prepared'] = prepare(contract, year=year, **options)
        except SourceError as e:
            st.session_state['prepared'] = {'documents': [], 'warnings': [str(e)], 'extraction': None, 'pdf': b'', 'document': None}
    prepared = st.session_state.get('prepared')
    if prepared is None:
        return
    st.subheader('2. Revisar datos y obligaciones')
    for warning in prepared['warnings']:
        st.warning(warning)
    with st.expander(f'Consultar SECOP o cargar {source_label_text}'):
        sources = ([row for score, row in ranked_sources(prepared['documents'], contract.fields['referencia'], year) if score >= 80]
                   if year is not None else [])
        if sources:
            row = st.selectbox('Documentos PDF o ZIP según el año del contrato', sources,
                format_func=lambda r: f'{r.get("nombre_archivo")} · ID {r.get("id_documento")} · {r.get("fecha_carga", "")[:10]}', key='pdf_select_' + selection)
            if st.button('Extraer de este documento', key='extract_selected'):
                try:
                    with st.spinner('Leyendo el documento…'):
                        prepared = {**prepared, **extract_document(row, year)}
                    st.session_state['prepared'] = prepared
                except SourceError as e:
                    st.error(str(e))
        manual_pdf = st.file_uploader(f'PDF alternativo: {source_label_text}', type=['pdf'], key='manual_' + selection)
        if st.button('Extraer del PDF cargado', disabled=manual_pdf is None or year is None, key='extract_uploaded'):
            try:
                prepared = apply_extraction(prepared, manual_pdf.getvalue(), manual_pdf.name, year)
                st.session_state['prepared'] = prepared
            except SourceError as e:
                st.error(str(e))
        st.caption('Si la columna está vacía, puedes consultar SECOP, cargar un PDF o transcribir las obligaciones en el campo de revisión.')
    extraction = prepared['extraction']
    document = prepared['document'] or {}
    source_name = document.get('nombre_archivo', 'Transcripción manual')
    source_url = document_url(document)
    pdf_sha = hashlib.sha256(prepared['pdf']).hexdigest() if prepared['pdf'] else ''
    token = fingerprint([selection, year, st.session_state['catalog'].sha256, pdf_sha, source_name])
    if st.session_state.get('extraction_token') != token:
        st.session_state.pop('output', None)
        st.session_state['extraction_token'] = token
    if extraction:
        st.success(f'{len(extraction.obligations)} obligaciones localizadas en {source_name}.')
        if document.get('_archivo_zip'):
            st.caption(f'PDF extraído de: {document["_archivo_zip"]}.')
        if document.get('_dataset'):
            st.caption(f'Fuente SECOP: {DOCUMENT_DATASETS.get(document["_dataset"], document["_dataset"])} · vinculado al {document.get("_asociacion", "contrato")}.')
        for warning in extraction.warnings:
            st.warning(warning)
        with st.expander('Ver evidencia y páginas de origen'):
            st.dataframe(extraction.obligations, hide_index=True)
            if prepared['pdf']:
                st.download_button('Descargar PDF consultado', prepared['pdf'], limpiar_nombre_archivo(source_name), 'application/pdf')
            st.text_area('Texto de la sección', extraction.section, height=250, disabled=True, key='section_' + token)
    fields = dict(contract.fields)
    labels = [('referencia', 'Número del contrato'), ('contratista', 'Contratista'),
              ('tipo_documento', 'Tipo de documento'), ('documento', 'Identificación'),
              ('valor', 'Valor total reportado'), ('estado', 'Estado del contrato'),
              ('inicio', 'Fecha de inicio'), ('fin', 'Fecha de finalización'), ('plazo', 'Plazo contractual reportado')]
    cols = st.columns(2)
    for index, (key, label) in enumerate(labels):
        fields[key] = cols[index % 2].text_input(label, fields.get(key, ''), key=token + '_' + key)
    fields['objeto'] = st.text_area('Objeto contractual', fields['objeto'], height=120, key=token + '_objeto')
    original_items = extraction.obligations if extraction else []
    original_text = '\n'.join(o['texto'] for o in original_items)
    raw = st.text_area('Obligaciones específicas (una por línea)', original_text, height=300, key=token + '_obligaciones')
    obligations = [re.sub(r'^\d+[.)]\s+', '', line.strip()) for line in raw.splitlines() if line.strip()]
    manual_source = st.text_input('Fuente de las obligaciones transcritas', value='', key=token + '_manual_source') if not extraction else ''
    if not extraction and manual_source.strip():
        source_name = manual_source.strip()
    output_state = fingerprint([fields, obligations, issued, signer, role, source_name, source_url, pdf_sha, year])
    if st.session_state.get('output_state') != output_state:
        st.session_state.pop('output', None)
    st.subheader('3. Generar y descargar')
    if st.button('Generar certificado Word', type='primary', key='generate'):
        try:
            content = build_certificate(fields, obligations, issued, signer, role, source_name, source_url)
            trace = audit(contract, st.session_state['catalog'].sha256, fields, obligations, original_items,
                          source_name, pdf_sha, source_url, issued, signer, role, year=year, document=document)
            st.session_state['output'] = {'docx': content, 'audit': json.dumps(trace, ensure_ascii=False, indent=2).encode('utf-8')}
            st.session_state['output_state'] = output_state
        except SourceError as e:
            st.error(str(e))
    output = st.session_state.get('output')
    if output:
        st.success('Certificado preparado. Puedes descargar el Word y su trazabilidad.')
        filename = 'Certificado_' + limpiar_nombre_archivo(fields['referencia'])
        st.download_button('Descargar certificado Word', output['docx'], filename + '.docx',
                           'application/vnd.openxmlformats-officedocument.wordprocessingml.document', type='primary')
        st.download_button('Descargar trazabilidad', output['audit'], filename + '_trazabilidad.json', 'application/json')


if __name__ == '__main__':
    main()

