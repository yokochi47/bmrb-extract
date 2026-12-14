"""Validation-report parsing shared by the backend API and the Prefect flows.

Geometry outliers (pdbx_validate_* categories of the converted mmCIF) and the
NmrDpUtility error/warning groups. Used by GET /api/coordinate_validation and
GET /api/nmr_validation (app.py) and by process_session, which hands the
acknowledgeable groups to the PDF report (Sections 10 / 11) as warnings.json, so
the summary page and the PDF cannot drift apart.
"""

import html
import re
from pathlib import Path

# ── Coordinate geometry validation (pdbx_validate_* outliers in the converted mmCIF) ──

# Display order + friendly labels for the geometry-outlier categories maxit writes
# into the converted coordinate. Categories absent from a given file are skipped.
# pdbx_validate_planes_atom is folded into pdbx_validate_planes (nested atoms), so
# it is not listed here as a standalone metric.
# (category, label, description). The description is shown between the metric
# title and its outlier table on the summary page.
_VALIDATE_METRICS = [
    ('pdbx_validate_close_contact', 'Close contacts',
     'The following atoms were found to be less than 2.2 Å apart and are considered too '
     'close unless they are covalently bonded.'),
    ('pdbx_validate_symm_contact', 'Symmetry contacts',
     'The following atoms were found to be clashing with symmetry related atoms.'),
    ('pdbx_validate_rmsd_bond', 'Bond length outliers',
     'The following bond lengths were found to be significantly different from the '
     'expected bond length.'),
    ('pdbx_validate_rmsd_angle', 'Bond angle outliers',
     'The following bond angles were found to be significantly different from the '
     'expected bond angle.'),
    ('pdbx_validate_torsion', 'Torsion (Ramachandran) outliers',
     'The following backbone torsion (Ramachandran) outliers were identified.'),
    ('pdbx_validate_peptide_omega', 'Peptide omega outliers',
     'The following cis-peptides were detected in your coordinates. Please check these '
     'are expected.'),
    ('pdbx_validate_main_chain_plane', 'Main-chain planarity outliers',
     'The following main chain planarity outliers were identified.'),
    ('pdbx_validate_planes', 'Planarity outliers',
     'The following planarity outliers were identified.'),
    ('pdbx_validate_chiral', 'Chirality outliers',
     'The following atoms have unexpected chirality.'),
    ('pdbx_validate_polymer_linkage', 'Polymer linkage outliers',
     'The following bond lengths between adjacent residues were found to be significantly '
     'different from the expected bond length.'),
]

_MMCIF_TOKEN_RE = re.compile(r"'[^']*'|\"[^\"]*\"|\S+")


def _mmcif_tokens(line):
    """Tokenize an mmCIF data line, honoring '...'/"..." quoting; map ?/. to ''."""
    out = []
    for tok in _MMCIF_TOKEN_RE.findall(line):
        if len(tok) >= 2 and tok[0] in "'\"" and tok[-1] == tok[0]:
            tok = tok[1:-1]
        elif tok in ('?', '.'):
            tok = ''
        out.append(tok)
    return out


def _parse_validation_categories(path):
    """Extract pdbx_validate_* categories from an mmCIF file into
    {category: {'columns': [item...], 'rows': [[val...]]}}.

    Pure-Python and line-oriented; handles both loop_ tables and single-row
    key-value categories. These categories carry no multiline (;...;) text fields,
    so a whitespace tokenizer with quote handling is sufficient. Rows in a loop_
    may wrap across physical lines, so the data section is read as a flat token
    stream and chunked into rows of len(columns).
    """
    cats = {}
    try:
        lines = Path(path).read_text(errors='ignore').splitlines()
    except OSError:
        return cats
    _STOP = ('_', '#', ';')
    i, n = 0, len(lines)
    while i < n:
        stripped = lines[i].strip()
        if stripped == 'loop_':
            i += 1
            headers = []
            while i < n and lines[i].lstrip().startswith('_'):
                headers.append(lines[i].strip().split()[0])
                i += 1
            cat = headers[0].split('.', 1)[0].lstrip('_') if headers else ''
            items = [h.split('.', 1)[1] for h in headers if '.' in h]
            target = cat.startswith('pdbx_validate_')
            toks = []
            while i < n:
                ds = lines[i].strip()
                if not ds or ds[0] in _STOP or ds in ('loop_', 'stop_') or ds.startswith(('data_', 'save_')):
                    if ds == '':
                        i += 1
                        continue
                    break
                if target:
                    toks.extend(_mmcif_tokens(lines[i]))
                i += 1
            if target and items:
                ncol = len(items)
                cats[cat] = {
                    'columns': items,
                    'rows': [toks[j:j + ncol] for j in range(0, len(toks) - ncol + 1, ncol)],
                }
        elif stripped.startswith('_pdbx_validate_'):
            # single-row key-value form: "_cat.item  value" (value may wrap to next line)
            toks = _mmcif_tokens(lines[i])
            tag = toks[0]
            cat = tag.split('.', 1)[0].lstrip('_')
            item = tag.split('.', 1)[1] if '.' in tag else tag
            if len(toks) > 1:
                val = toks[1]
            else:
                val = ''
                if i + 1 < n and not lines[i + 1].lstrip().startswith('_'):
                    nxt = _mmcif_tokens(lines[i + 1])
                    if nxt:
                        val = nxt[0]
                        i += 1
            d = cats.setdefault(cat, {'columns': [], 'rows': [[]]})
            d['columns'].append(item)
            d['rows'][0].append(val)
            i += 1
        else:
            i += 1
    return cats


def _join(get, *items, sep=':'):
    """Join non-empty item values into one cell (e.g. 'A:ASP:84:OD1')."""
    return sep.join(v for v in (get(it) for it in items) if v).strip()


# Curated columns per metric: (headers, [builder(get)->str ...]). `get(item)`
# returns a cell value for the current row. Metrics not listed fall back to the
# generic all-populated-columns renderer.
_CURATION = {
    'pdbx_validate_close_contact': (
        ['Model #', 'Atom 1', 'Atom 2', 'Distance (Å)'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: _join(g, 'auth_asym_id_1', 'auth_comp_id_1', 'auth_seq_id_1', 'auth_atom_id_1'),
            lambda g: _join(g, 'auth_asym_id_2', 'auth_comp_id_2', 'auth_seq_id_2', 'auth_atom_id_2'),
            lambda g: g('dist'),
        ],
    ),
    'pdbx_validate_rmsd_bond': (
        ['Model #', 'Auth_asym_ID', 'Bond', 'Value (Å)', 'Deviation (Å)'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: g('auth_asym_id_1'),
            lambda g: f"{_join(g, 'auth_comp_id_1', 'auth_seq_id_1')}: "
                      f"{g('auth_atom_id_1')}–{g('auth_atom_id_2')}",
            lambda g: g('bond_value'),
            lambda g: g('bond_deviation'),
        ],
    ),
    'pdbx_validate_rmsd_angle': (
        ['Model #', 'Auth_asym_ID', 'Residue', 'Atoms', 'Value (°)', 'Deviation (°)'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: g('auth_asym_id_1'),
            lambda g: _join(g, 'auth_comp_id_1', 'auth_seq_id_1'),
            lambda g: f"{g('auth_atom_id_1')}-{g('auth_atom_id_2')}-{g('auth_atom_id_3')}",
            lambda g: g('angle_value'),
            lambda g: g('angle_deviation'),
        ],
    ),
    'pdbx_validate_torsion': (
        ['Model #', 'Auth_asym_ID', 'Residue', 'Phi (°)', 'Psi (°)'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: g('auth_asym_id'),
            lambda g: _join(g, 'auth_comp_id', 'auth_seq_id'),
            lambda g: g('phi'),
            lambda g: g('psi'),
        ],
    ),
    'pdbx_validate_peptide_omega': (
        ['Model #', 'Auth_asym_ID', 'Residues', 'Omega (°)'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: g('auth_asym_id_1'),
            lambda g: f"{_join(g, 'auth_comp_id_1', 'auth_seq_id_1')}–"
                      f"{_join(g, 'auth_comp_id_2', 'auth_seq_id_2')}",
            lambda g: g('omega'),
        ],
    ),
    'pdbx_validate_main_chain_plane': (
        ['Model #', 'Auth_asym_ID', 'Residue', 'Improper torsion angle (°)'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: g('auth_asym_id'),
            lambda g: _join(g, 'auth_comp_id', 'auth_seq_id'),
            lambda g: g('improper_torsion_angle'),
        ],
    ),
    'pdbx_validate_planes': (
        ['Model #', 'Auth_asym_ID', 'Residue', 'RMSD (Å)', 'Type'],
        [
            lambda g: g('PDB_model_num'),
            lambda g: g('auth_asym_id'),
            lambda g: _join(g, 'auth_comp_id', 'auth_seq_id'),
            lambda g: g('rmsd'),
            lambda g: g('type'),
        ],
    ),
}


def _row_getter(data):
    """Return a function(row_index) -> get(item) for the parsed category `data`."""
    idx = {item: k for k, item in enumerate(data['columns'])}
    rows = data['rows']

    def for_row(r):
        row = rows[r]
        return lambda item: row[idx[item]] if item in idx and idx[item] < len(row) else ''

    return for_row


def _generic_columns(data):
    """All populated columns of a category (drop columns empty in every row, but
    keep 'id'); returns (columns, rows)."""
    items, rows = data['columns'], data['rows']
    keep = [
        k for k, item in enumerate(items)
        if item == 'id' or any(k < len(row) and row[k] for row in rows)
    ]
    cols = [items[k] for k in keep]
    out = [[row[k] if k < len(row) else '' for k in keep] for row in rows]
    return cols, out


def _plane_atoms(cats):
    """Map a pdbx_validate_planes id -> [atom labels] from pdbx_validate_planes_atom
    (the child category), if present. The child references the parent plane id via
    an item whose name contains 'planes_id'/'plane_id'."""
    data = cats.get('pdbx_validate_planes_atom')
    if not data:
        return {}
    cols = data['columns']
    link = next((c for c in cols if 'planes_id' in c or 'plane_id' in c), None)
    atom = next((c for c in cols if c in ('auth_atom_id', 'label_atom_id')), None)
    if link is None or atom is None:
        return {}
    li, ai = cols.index(link), cols.index(atom)
    mapping = {}
    for row in data['rows']:
        if li < len(row) and ai < len(row) and row[ai]:
            mapping.setdefault(row[li], []).append(row[ai])
    return mapping


def _curate_metrics(cats):
    """Build the ordered, present-only list of curated metric tables from parsed
    categories. pdbx_validate_planes gets its atoms nested from planes_atom."""
    metrics = []
    plane_atoms = _plane_atoms(cats)
    for cat, label, description in _VALIDATE_METRICS:
        data = cats.get(cat)
        if not data or not data['rows']:
            continue
        spec = _CURATION.get(cat)
        if spec:
            columns, builders = spec
            get_for = _row_getter(data)
            rows = [[b(get_for(r)) for b in builders] for r in range(len(data['rows']))]
        else:
            columns, rows = _generic_columns(data)
        metric = {'key': cat[len('pdbx_validate_'):], 'label': label,
                  'description': description, 'count': len(rows), 'columns': columns}
        if cat == 'pdbx_validate_planes' and plane_atoms:
            id_idx = data['columns'].index('id') if 'id' in data['columns'] else None
            nested = []
            for r, cells in enumerate(rows):
                pid = data['rows'][r][id_idx] if id_idx is not None and id_idx < len(data['rows'][r]) else None
                nested.append({'cells': cells, 'atoms': plane_atoms.get(pid, [])})
            metric['nested'] = True
            metric['rows'] = nested
        else:
            metric['rows'] = rows
        metrics.append(metric)
    return metrics


# ── NMR data validation (NmrDpUtility error/warning report) ────────────────────

# Error types that block a deposition (the "real" errors). Mirrors the flow's
# _BLOCKING_ERROR_TYPES / utils_nmr.nmr_dp_report_is_real_error.
_NMR_BLOCKING_ERROR_TYPES = (
    'format_issue',
    'coordinate_issue',
    'content_mismatch',
    'missing_mandatory_content',
    'sequence_mismatch',
    'atom_not_found',
    'hydrogen_not_instantiated',
)

# Warnings already auto-remediated (level 0). Mirrors the flow's
# _IGNORABLE_WARNING_TYPES / utils_nmr.ignorable_warning_types.
_NMR_IGNORABLE_WARNING_TYPES = (
    'atom_nomenclature_mismatch',
    'auth_atom_nomenclature_mismatch',
    'ccd_mismatch',
    'corrected_format_issue',
    'disordered_index',
    'enum_mismatch_ignorable',
    'skipped_saveframe_category',
    'skipped_loop_category',
)

_NMR_WARNING_LEVEL_3 = (
    'concatenated_sequence', 'not_superimposed_model', 'exactly_overlaid_model',
    'conflicted_data', 'conflicted_mr_data', 'conflicted_peak_list',
    'encouragement', 'unsupported_mr_data', 'unsupported_peak_list',
)

# Level → header color (0 added vs the Django original; user's scheme).
_NMR_WARNING_COLORS = {0: 'lightgray', 1: 'lightyellow', 2: 'khaki', 3: 'gold', 4: 'orange'}


def _nmr_warning_level(wtype):
    """Port of utils_nmr.nmr_dp_report_get_warning_level."""
    if wtype == 'total' or wtype in _NMR_IGNORABLE_WARNING_TYPES:
        return 0
    if 'missing' in wtype or 'anomalous' in wtype:
        return 4
    if wtype in _NMR_WARNING_LEVEL_3:
        return 3
    if wtype in ('unusual/rare_data', 'insufficient_data', 'unsupported_mr_data', 'unsupported_peak_list'):
        return 1
    if 'data' in wtype or 'skipped' in wtype or wtype == 'inconsistent_peak_list':
        return 2
    return 1


def _nmr_title(item):
    """Port of utils_nmr.nmr_dp_report_title (constraint->restraint, capitalize)."""
    s = item.replace('constraint', 'restraint')
    return s[0].upper() + s[1:].replace('_', ' ') if s else s


def _nmr_loc(item, model_file_name):
    """Port of utils_nmr.nmr_dp_report_loc -> location HTML for one item. Values are
    HTML-escaped; <b> labels and newlines preserved."""
    e = html.escape
    ret = ''
    rl = item.get('row_locations')
    rl1 = item.get('row_location')
    if isinstance(rl, dict):
        for k, v in rl.items():
            ret += '<b>' + e(str(k)) + ':</b>&nbsp;'
            for r in v:
                ret += e(str(r)) + ' and '
            ret = ret[:-5] + ', '
    elif isinstance(rl1, dict):
        for k, v in rl1.items():
            ret += '<b>' + e(str(k)) + ':</b>&nbsp;' + e(str(v)) + ', '
    if 'category' in item:
        if ret:
            ret += '\n'
        ret += '<b>Category:</b>&nbsp;' + e(str(item['category'])) + ', '
    if 'sf_framecode' in item:
        if ret:
            ret += '\n'
        sf = item['sf_framecode']
        ret += '<b>Saveframe:</b>&nbsp;' + (e(str(sf)) if sf else '?') + ', '
    if 'file_name' in item:
        fn = e(str(item['file_name']))
        if 'inheritable' in item:
            ret += '<b>Uploaded&nbsp;exptl.&nbsp;file:</b>&nbsp;' + fn + ', '
        elif item['file_name'] == model_file_name:
            if ret:
                ret += '\n'
            ret += '<b>Coordinate&nbsp;file:</b>&nbsp;' + fn + ', '
        elif not ret:
            ret += '<b>NMR&nbsp;data&nbsp;file:</b>&nbsp;' + fn + ', '
    return ret[:-2] if ret else ''


def _nmr_describe(item, is_error):
    """Description cell HTML: optional Subtotal label + description; for errors wrap a
    trailing '[Syntax error…' in <pre> (port of nmr_dp_report_handle_syntax_error)."""
    parts = ''
    subtotal = item.get('subtotal')
    if isinstance(subtotal, int) and subtotal > 1:
        parts += f'<b>Subtotal:</b> {subtotal}<br />'
    desc = str(item.get('description', ''))
    # The marker may carry a qualifier, e.g. '[Syntax error as a TOPSPIN spectral
    # peak list file]', so match the bracketed prefix only.
    idx = desc.find('[Syntax error') if is_error else -1
    if idx >= 0:
        parts += html.escape(desc[:idx]) + '<pre>' + html.escape(desc[idx:]) + '</pre>'
    else:
        parts += html.escape(desc)
    return parts


def _nmr_model_file_name(report):
    """Coordinate file name from the report's input_sources (content_type=='model')."""
    for src in (report.get('information', {}).get('input_sources') or []):
        if isinstance(src, dict) and src.get('content_type') == 'model':
            return src.get('file_name')
    return None


def _parse_nmr_report(report, combined, model_file_name):
    """Build (errors, warnings) groups from an NmrDpUtility JSON report. errors:
    every type except 'total' (real = combined or designated type). warnings: from
    `warning` grouped by level, plus `corrected_warning` as level 0 (corrected)."""
    errors = []
    for etype, items in (report.get('error') or {}).items():
        if etype == 'total' or not items:
            continue
        real = combined or etype in _NMR_BLOCKING_ERROR_TYPES
        if etype == 'internal_error':
            rows = [{'location': '', 'description': html.escape(str(m)), 'active': True}
                    for m in items]
        else:
            rows = [{'location': _nmr_loc(m, model_file_name),
                     'description': _nmr_describe(m, True), 'active': real}
                    for m in items if isinstance(m, dict)]
        errors.append({'type': etype, 'title': _nmr_title(etype), 'real': real,
                       'count': len(items), 'rows': rows})
    errors.sort(key=lambda g: not g['real'])  # real errors first

    def _warn_groups(src, corrected):
        out = []
        for wtype, items in (src or {}).items():
            if wtype == 'total' or not items:
                continue
            level = 0 if corrected else _nmr_warning_level(wtype)
            rows = [{'location': _nmr_loc(m, model_file_name),
                     'description': _nmr_describe(m, False),
                     'active': m.get('status') == 'A'}
                    for m in items if isinstance(m, dict)]
            out.append({'type': wtype, 'title': _nmr_title(wtype), 'level': level,
                        'color': _NMR_WARNING_COLORS[level], 'count': len(items),
                        'corrected': corrected, 'rows': rows})
        return out

    warnings = _warn_groups(report.get('warning'), False) + \
        _warn_groups(report.get('corrected_warning'), True)
    warnings.sort(key=lambda g: (-g['level'], g['corrected']))
    return errors, warnings


# ── Public API ─────────────────────────────────────────────────────────────────

parse_validation_categories = _parse_validation_categories
curate_metrics = _curate_metrics
parse_nmr_report = _parse_nmr_report
nmr_model_file_name = _nmr_model_file_name


def acknowledgeable_warnings(cif_path, report):
    """The issue groups the summary page asks the user to acknowledge, minus the
    errors: {'model': [metric...] | None, 'nmr': [warning group...]}.

    `model` mirrors the summary page's geo:* tables — None when there is no
    converted coordinate (validation unavailable), [] when it has no outliers.
    `nmr` mirrors nmrWarnAck (level >= 1); level-0 (ignorable / corrected)
    groups are dropped. The `combined` flag only affects errors, so False here.
    """
    model = None
    if cif_path is not None and Path(cif_path).is_file():
        model = _curate_metrics(_parse_validation_categories(cif_path))
    _, warnings = _parse_nmr_report(report or {}, False, _nmr_model_file_name(report or {}))
    return {'model': model, 'nmr': [g for g in warnings if g['level'] >= 1]}
