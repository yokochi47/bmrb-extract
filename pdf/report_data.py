"""Chemical-shift chart data-shaping for the PDF report (Section 5).

These functions turn the raw report JSON's `random_coil_index` / `histogram`
into the PerResidueLine / HistogramChart shapes the shared chart builders
(report-charts.ts, via render_charts.mjs) consume — the RCI/S² and NMR-RMSD
per-residue line charts and the Z-score chemical-shift histograms.

PORTED VERBATIM from backend/app/app.py (the /api/output_statistics endpoint's
`_rci_charts` / `_histogram_chart` and their dependencies). Keep in sync with
app.py if that shaping changes — both must agree so the PDF matches the web
report. Only the chem-shift subset is ported here (no discrepancy / dihedral /
per-residue-constraint charts, which the PDF does not render).
"""
import math
import re

_SUPERSCRIPT = str.maketrans('0123456789', '⁰¹²³⁴⁵⁶⁷⁸⁹')
_ISOTOPE_RE = re.compile(r'(\d+)([a-zA-Z]+)')
_STRUCT_CONF_TYPES = {'HELX': 'helix', 'STRN': 'strand', 'TURN': 'turn'}


def _normalize_label(key):
    """Format an isotope-bearing key (e.g. '1h_chemical_shifts') into a
    superscript-mass element label (¹H / ¹³C / ¹⁵N); otherwise prettify."""
    m = _ISOTOPE_RE.search(key)
    if m:
        return m.group(1).translate(_SUPERSCRIPT) + m.group(2).upper()
    key = key[0].upper() + key[1:]
    key = (key.replace('_constraints', '')
           .replace('backbone-backbone', '(bb-bb)')
           .replace('backbone-sidechain', '(bb-sc)')
           .replace('sidechain-sidechain', '(sc-sc)'))
    return key.replace('_', ' ').strip()


def _constraint_order(key):
    """Canonical display order for a distance-restraint constraint-type key;
    non-distance keys (chem-shift isotopes) fall to the end (stable)."""
    k = key.lower()
    if 'backbone-backbone' in k:
        sub = 0
    elif 'backbone-sidechain' in k:
        sub = 1
    elif 'sidechain-sidechain' in k:
        sub = 2
    else:
        sub = 3
    if k.startswith('intra'):
        return (0, 0)
    if k.startswith('sequential'):
        return (1, sub)
    if k.startswith('medium'):
        return (2, sub)
    if k.startswith('long'):
        return (3, 0)
    if k.startswith('inter'):
        return (4, 0)
    if k.startswith('symmetric'):
        return (5, 0)
    return (99, 0)


def _annotation_x(value, rov, inverse=False):
    """Precise fractional position of `value` on the hidden marker axis (0 … n+1)
    overlaying the histogram's category axis."""
    r0, rn, n = rov[0], rov[-1], len(rov)
    if rn == r0:
        return 0.0
    frac = (value - r0) / (rn - r0) * n
    return max(0.0, min(n + 1.0, n + 1.0 - frac if inverse else frac))


def _histogram_annotations(h, inverse=False):
    """Per-outlier annotations (dashed marker + label) for a Z-score histogram."""
    rov = h.get('range_of_values') or []
    ann = h.get('annotations') or []
    if len(rov) < 2 or not ann:
        return []
    scale = rov[1] - rov[0]
    out = []
    for a in sorted(ann, key=lambda x: -(x.get('z_score') or 0)):
        z = a.get('z_score')
        if not isinstance(z, (int, float)) or not scale:
            continue
        out.append({
            'x': _annotation_x(z, rov, inverse),
            'anomalous': a.get('level') == 'anomalous',
            'text': (f"{a.get('chain_id')}:{a.get('seq_id')}:{a.get('comp_id')}:"
                     f"{a.get('atom_id')}, {a.get('value')} ppm, Z score {z}"),
        })
    return out


def histogram_chart(stat_list, inverse=False, annotate=_histogram_annotations):
    """Build [{label, categories, series, annotations}] from a stats list's
    `histogram` ({range_of_values, number_of_values: {key: [counts]}})."""
    charts = []
    for st in stat_list or []:
        h = st.get('histogram')
        if not isinstance(h, dict) or not h.get('range_of_values'):
            continue
        rov = h.get('range_of_values')
        scale = rov[1] - rov[0]
        categories = [f'({v + scale}, {v}]' if inverse else f'[{v}, {v + scale})'
                      for v in h['range_of_values']]
        nov = h.get('number_of_values') or {}
        series = [
            {'name': _normalize_label(k), 'data': v}
            for k, v in sorted(nov.items(), key=lambda kv: _constraint_order(kv[0]))
            if isinstance(v, list) and any(v)
        ]
        if series:
            charts.append({'label': st.get('sf_framecode', ''),
                           'categories': categories, 'series': series,
                           'annotations': annotate(h, inverse)})
    return charts


def _sc_type(sc):
    """Secondary-structure class from a struct_conf token (e.g. 'HELX_P:AA1')."""
    if not sc:
        return None
    head = re.split(r'[_:]', str(sc), maxsplit=1)[0].upper()
    return _STRUCT_CONF_TYPES.get(head)


def _struct_conf_bands(struct_conf):
    """Collapse runs of the same struct_conf value into colored bands
    [{start, end, type, label}] (indices into the residue list)."""
    bands = []
    sc_list = struct_conf or []
    i, n = 0, len(sc_list)
    while i < n:
        typ = _sc_type(sc_list[i])
        if typ is None:
            i += 1
            continue
        j = i
        while j + 1 < n and sc_list[j + 1] == sc_list[i]:
            j += 1
        label = sc_list[i]
        bands.append({'start': i, 'end': j, 'type': typ, 'label': label})
        i = j + 1
    return bands


def _domain_bands(domain_id):
    """Collapse runs of the same domain_id into bands [{start, end, type, label}].
    domain_id > 0 → 'core'; == -1 → 'unmodeled'; else → gap (no band)."""
    bands = []
    dom = domain_id or []
    i, n = 0, len(dom)
    while i < n:
        d = dom[i]
        if not isinstance(d, int) or (d != -1 and d <= 0):
            i += 1
            continue
        j = i
        while j + 1 < n and dom[j + 1] == d:
            j += 1
        if d == -1:
            bands.append({'start': i, 'end': j, 'type': 'unmodeled',
                          'label': 'unmodeled residues'})
        else:
            bands.append({'start': i, 'end': j, 'type': 'core',
                          'label': f'well-defined core {d}'})
        i = j + 1
    return bands


# --- Completeness of resonance assignments (5.x.2) --------------------------- #
# Mirrors the frontend COMPLETENESS_ROWS / NUCLEUS_COLUMNS / buildCompletenessView.

COMPLETENESS_ROWS = [
    ('completeness_of_backbone_assignments', 'Backbone'),
    ('completeness_of_sidechain_assignments', 'Sidechain'),
    ('completeness_of_aromatic_assignments', 'Aromatic'),
    ('completeness_of_sugar_assignments', 'Sugar'),
    ('completeness_of_base_assignments', 'Base'),
    ('completeness_of_overall_assignments', 'Overall'),
]
NUCLEUS_COLUMNS = ['Total', '¹H', '¹³C', '¹⁵N', '³¹P']


def _nucleus_column(atom_group):
    g = (atom_group or '').lower()
    if '1h' in g:
        return '¹H'
    if '13c' in g:
        return '¹³C'
    if '15n' in g:
        return '¹⁵N'
    if '31p' in g:
        return '³¹P'
    return 'Total'


def _round_half_up(x):
    """Round half away from zero, matching JavaScript's Math.round (the frontend);
    Python's built-in round() uses banker's rounding, which differs at x.5."""
    return math.floor(x + 0.5)


def _fmt_completeness_cell(e):
    if not e:
        return '– / –'
    a = e.get('number_of_assigned_shifts') or 0
    t = e.get('number_of_target_shifts') or 0
    comp = e.get('completeness')
    if comp is not None:
        pct = _round_half_up(comp * 100)
    elif t:
        pct = _round_half_up(a / t * 100)
    else:
        pct = None
    return f'{a}/{t}' if pct is None else f'{a}/{t} ({pct}%)'


def _by_nucleus(entries):
    m = {}
    for e in entries or []:
        col = _nucleus_column(e.get('atom_group'))
        if col not in m:
            m[col] = e
    return m


def completeness_view(region):
    """Pivot a completeness-region object into {columns, rows, overall_*, stereo}
    or None when empty (mirrors buildCompletenessView)."""
    if not region:
        return None
    present = set()
    for key, _ in COMPLETENESS_ROWS:
        for e in region.get(key) or []:
            if e.get('atom_group'):
                present.add(_nucleus_column(e['atom_group']))
    if not present:
        return None
    columns = [n for n in NUCLEUS_COLUMNS if n in present]
    rows = []
    for key, label in COMPLETENESS_ROWS:
        arr = region.get(key)
        if not arr:
            continue
        bg = _by_nucleus(arr)
        rows.append({'label': label, 'cells': [_fmt_completeness_cell(bg.get(c)) for c in columns]})
    if not rows:
        return None
    overall = _by_nucleus(region.get('completeness_of_overall_assignments')).get('Total')
    stereo_by = _by_nucleus(region.get('completeness_of_stereomethyl_assignments'))
    stereo = stereo_by.get('Total') or (region.get('completeness_of_stereomethyl_assignments') or [None])[0]
    return {
        'columns': columns,
        'rows': rows,
        'overall_pct': (_round_half_up(overall['completeness'] * 100)
                        if overall and overall.get('completeness') is not None else None),
        'overall_assigned': overall.get('number_of_assigned_shifts') if overall else None,
        'overall_target': overall.get('number_of_target_shifts') if overall else None,
        'stereo': ({'assigned': stereo.get('number_of_assigned_shifts') or 0,
                    'target': stereo.get('number_of_target_shifts') or 0} if stereo else None),
    }


# --- Atom-name mapping history (5.x.1) --------------------------------------- #
# Ported from the backend _atom_name_mapping / _atom_mapping_normal.

def _atom_mapping_normal(atom_name, atom_ids):
    """Whether an original → IUPAC atom-name mapping looks expected."""
    if not atom_name or not atom_ids:
        return True

    def matches(name):
        return bool(name) and (
            any(a.startswith(name) for a in atom_ids)
            or any(name.startswith(a) for a in atom_ids)
        )

    if matches(atom_name):
        return True
    name = atom_name.replace('#', '').replace('%', '').replace('*', '')
    if name and name[0] in ('Q', 'M'):
        name = 'H' + name[1:]
    if name and name[0] in ('1', '2', '3'):
        name = name[1:] + name[0]
    if matches(name):
        return True
    if (len(name) > 2 and name[-1].isdigit()
            and (not name[-2].isdigit() or atom_ids[0].startswith(name[:-1]))):
        if matches(name[:-1]):
            return True
    return False


def atom_name_mapping(st):
    """[{comp_id, history:[{name, atoms, unusual}]}] for one saveframe."""
    out = []
    for m in st.get('atom_name_mapping') or []:
        history = []
        for h in m.get('history') or []:
            name = h.get('atom_name', '')
            atom_ids = [str(a) for a in (h.get('atom_id') or [])]
            history.append({'name': name, 'atoms': ', '.join(atom_ids),
                            'unusual': not _atom_mapping_normal(name, atom_ids)})
        if history:
            out.append({'comp_id': m.get('comp_id', ''), 'history': history})
    return out


# constraints_per_residue keys that are residue coordinates, not value series.
_PER_RESIDUE_SKIP = {'chain_id', 'seq_id', 'comp_id', 'struct_conf'}


def _value_label(key):
    """Per-residue value-series label: 'H-N_bond_vectors' → 'H-N bond vectors'
    (mirrors the backend _angle_label)."""
    base = key.replace('_angle_constraints', '').replace('_constraints', '')
    return base.replace('_', ' ')


def per_residue_value_charts(stat_list, ymin=None, ymax=None):
    """Per-chain per-residue VALUE line charts (e.g. observed RDC) from
    `constraints_per_residue`; None values are kept (line gaps). Mirrors the
    backend _per_residue_value_charts (summary page / download page §9)."""
    charts = []
    for st in stat_list or []:
        for pr in st.get('constraints_per_residue') or []:
            seq = pr.get('seq_id') or []
            comp = pr.get('comp_id') or []
            if not seq:
                continue
            cats = [f"{comp[i] if i < len(comp) else ''} {seq[i]}".strip() for i in range(len(seq))]
            series = [
                {'name': _value_label(k), 'data': v}
                for k, v in pr.items()
                if k not in _PER_RESIDUE_SKIP and isinstance(v, list)
                and any(x is not None for x in v)
            ]
            if series:
                charts.append({
                    'chain': pr.get('chain_id'), 'label': st.get('sf_framecode', ''),
                    'categories': cats, 'series': series,
                    'bands': _struct_conf_bands(pr.get('struct_conf')),
                    'ymin': ymin, 'ymax': ymax, 'threshold': None,
                })
    return charts


def rci_charts(chem_shift_list, auth=False):
    """RCI/S² (0–1) and NMR-RMSD (Å, with well-defined-region threshold)
    per-residue line charts from `random_coil_index`. auth=True keys residues by
    auth_chain_id/auth_seq_id (the coordinate scheme / download page)."""
    chain_key = 'auth_chain_id' if auth else 'chain_id'
    seq_key = 'auth_seq_id' if auth else 'seq_id'
    charts = []
    for st in chem_shift_list or []:
        for rci in st.get('random_coil_index') or []:
            seq = rci.get(seq_key) or []
            comp = rci.get('comp_id') or []
            if not seq:
                continue
            cats = [f"{comp[i] if i < len(comp) else ''} {seq[i]}".strip() for i in range(len(seq))]
            sc_bands = _struct_conf_bands(rci.get('struct_conf'))
            dom_bands = _domain_bands(rci.get('domain_id'))
            if sc_bands:
                # Secondary structure is annotated: keep it and add only the
                # unmodeled stretches (a residue absent from the coordinates has
                # no secondary structure, so the two never overlap). Unmodeled
                # first, so the more specific band paints on top.
                bands = [b for b in dom_bands if b['type'] == 'unmodeled'] + sc_bands
            else:
                # The model file carries no _struct_conf / _struct_sheet_range
                # (a pre-annotation OneDep coordinate file, or a nucleic-acid
                # entry): fall back to the well-defined cores and unmodeled
                # stretches, so the plot is banded like the NMR-RMSD one.
                bands = dom_bands
            chain = rci.get(chain_key)
            order = [
                {'name': nm, 'data': rci[k]}
                for k, nm in (('rci', 'RCI'), ('s2', 'S²'))
                if isinstance(rci.get(k), list) and any(x is not None for x in rci[k])
            ]
            sf = st.get('sf_framecode', '')
            if order:
                charts.append({'chain': chain, 'label': 'RCI / S²', 'sf': sf, 'categories': cats,
                               'series': order, 'bands': bands, 'ymin': 0, 'ymax': 1, 'threshold': None})
            rmsd = rci.get('nmr_rmsd')
            if isinstance(rmsd, list) and any(x is not None for x in rmsd):
                thr = rci.get('rmsd_in_well_defined_region')
                rmsd_vals = [x for x in rmsd if isinstance(x, (int, float))]
                ymax = max(max(rmsd_vals), 3.0) if rmsd_vals else 3.0
                charts.append({'chain': chain, 'label': 'NMR RMSD (Å)', 'sf': sf, 'categories': cats,
                               'series': [{'name': 'NMR RMSD', 'data': rmsd}],
                               'bands': dom_bands,
                               'ymin': 0, 'ymax': ymax,
                               'threshold': round(thr, 2) if isinstance(thr, (int, float)) else None})
    return charts


# --- File-type labels ------------------------------------------------------- #
# Human-readable labels for upload (input) and output file types. Kept in sync
# with frontend/src/app/pages/file-types.ts (FILE_TYPE_OPTIONS) and the
# OUTPUT_TYPE_LABELS map in page.download.ts.

INPUT_FILE_TYPE_LABELS = {
    'co-cif': 'Coordinates (PDBx/mmCIF format)',
    'co-pdb': 'Coordinates (PDB format)',
    'nm-shi': 'Assigned chemical shifts (NMR-STAR V3 or NEF)',
    'nm-shi-ari': 'Assigned chemical shifts (ARIA format)',
    'nm-shi-gar': 'Assigned chemical shifts (GARRET format)',
    'nm-shi-npi': 'Assigned chemical shifts (NMRPIPE format)',
    'nm-shi-oli': 'Assigned chemical shifts (OLIVIA format)',
    'nm-shi-pip': 'Assigned chemical shifts (PIPP format)',
    'nm-shi-ppm': 'Assigned chemical shifts (NMRVIEW/CAMRA format)',
    'nm-shi-st2': 'Assigned chemical shifts (NMR-STAR V2 format)',
    'nm-shi-xea': 'Assigned chemical shifts (XEASY format, aka. prot)',
    'nm-shi-bar': "Assigned chemical shifts (WSV/TSV/CSV; Residue per line, Atom per line, or SPARKY's list)",
    'nm-csp-ari': 'Perturbed chemical shifts (ARIA format)',
    'nm-csp-gar': 'Perturbed chemical shifts (GARRET format)',
    'nm-csp-npi': 'Perturbed chemical shifts (NMRPIPE format)',
    'nm-csp-oli': 'Perturbed chemical shifts (OLIVIA format)',
    'nm-csp-pip': 'Perturbed chemical shifts (PIPP format)',
    'nm-csp-ppm': 'Perturbed chemical shifts (NMRVIEW/CAMRA format)',
    'nm-csp-st2': 'Perturbed chemical shifts (NMR-STAR V2 format)',
    'nm-csp-xea': 'Perturbed chemical shifts (XEASY format, aka. prot)',
    'nm-csp-bar': "Perturbed chemical shifts (WSV/TSV/CSV; Residue per line, Atom per line, or SPARKY's list)",
    'nm-res-amb': 'NMR restraints (AMBER format)',
    'nm-res-ari': 'NMR restraints (ARIA format)',
    'nm-res-arx': 'NMR restraints (ARIA XML format)',
    'nm-res-bar': "NMR restraints (WSV/TSV/CSV with a header; MARDIGAS, AQUA's noe, or User-defined)",
    'nm-res-bio': 'NMR restraints (BIOSYM format, incl. INSIGHT-II)',
    'nm-res-cha': 'NMR restraints (CHARMM format)',
    'nm-res-cns': 'NMR restraints (CNS format)',
    'nm-res-cya': 'NMR restraints (CYANA format)',
    'nm-res-noa': 'NMR restraints (CYANA NOA format, aka. noe assignment)',
    'nm-res-dyn': 'NMR restraints (DYNAMO/PALES/TALOS format)',
    'nm-res-gro': 'NMR restraints (GROMACS format)',
    'nm-res-isd': 'NMR restraints (ISD format)',
    'nm-res-ros': 'NMR restraints (ROSETTA format)',
    'nm-res-sax': 'NMR restraints (SAXS profile containing columns for q, I(q), σ(I))',
    'nm-res-sch': 'NMR restraints (Schrödinger/ASL format)',
    'nm-res-st2': 'NMR restraints (NMR-STAR V2 format)',
    'nm-res-syb': 'NMR restraints (SYBYL format)',
    'nm-res-xpl': 'NMR restraints (XPLOR-NIH format)',
    'nm-res-oth': 'NMR restraints (other plain text format)',
    'nm-aux-amb': 'Topology (AMBER format)',
    'nm-aux-cha': 'Topology (CHARMM format)',
    'nm-aux-gro': 'Topology (GROMACS format)',
    'nm-aux-pdb': 'Topology (PDB format)',
    'nm-aux-xea': 'Topology (XEASY format, aka. prot)',
    'nm-pea-ari': 'Spectral peak list (ARIA format)',
    'nm-pea-ccp': 'Spectral peak list (CCPN format)',
    'nm-pea-oli': 'Spectral peak list (OLIVIA format)',
    'nm-pea-pip': 'Spectral peak list (NMRPIPE/PIPP format)',
    'nm-pea-pon': 'Spectral peak list (PONDEROSA format)',
    'nm-pea-spa': 'Spectral peak list (SPARKY format)',
    'nm-pea-sps': "Spectral peak list (SPARKY's save format, aka. ornament)",
    'nm-pea-top': 'Spectral peak list (TOPSPIN format)',
    'nm-pea-vie': 'Spectral peak list (NMRVIEW format)',
    'nm-pea-vnm': 'Spectral peak list (VNMR format)',
    'nm-pea-xea': 'Spectral peak list (XEASY format)',
    'nm-pea-xwi': 'Spectral peak list (XWINNMR format)',
    'nm-pea-bar': 'Spectral peak list (WSV/TSV with a header)',
    'nm-pea-any': 'Spectral peak list (any plain text format, auto format detection)',
    'nm-uni-nef': 'NMR unified data (NEF: NMR Exchange Format)',
    'nm-uni-str': 'NMR unified data (NMR-STAR V3 format)',
}

OUTPUT_FILE_TYPE_LABELS = {
    'pdbx': 'Coordinates (PDBx/mmCIF)',
    'nmr-star': 'NMR data (NMR-STAR)',
    'nef': 'NMR data (NEF)',
    'text_report': 'Conversion report (text)',
    'json_report': 'Conversion report (JSON)',
    'pdf_report': 'Conversion report (PDF)',
    'compressed': 'Archive',
}


def input_file_type_label(value):
    """Human-readable label for an upload file-type code (falls back to the code)."""
    return INPUT_FILE_TYPE_LABELS.get(value, value) if value else value


def output_file_type_label(value):
    """Human-readable label for an output file-type code (falls back to the code)."""
    return OUTPUT_FILE_TYPE_LABELS.get(value, value) if value else value
