import {
  afterRenderEffect,
  Component,
  computed,
  effect,
  ElementRef,
  inject,
  OnDestroy,
  signal,
  viewChild,
} from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { RouterLink } from '@angular/router';
import { Router } from '@angular/router';
import { firstValueFrom, Subscription, timer, TimeoutError } from 'rxjs';
import { switchMap, timeout } from 'rxjs/operators';
import { ButtonModule } from 'primeng/button';
import { CardModule } from 'primeng/card';
import { CheckboxModule } from 'primeng/checkbox';
import { DialogModule } from 'primeng/dialog';
import { DividerModule } from 'primeng/divider';
import { InputNumberModule } from 'primeng/inputnumber';
import { MessageModule } from 'primeng/message';
import { RadioButtonModule } from 'primeng/radiobutton';
import { SelectModule } from 'primeng/select';

import { PageService, TargetDepsys } from './page.service';
import { API_URL } from '../../site.config';
import { FILE_TYPE_OPTIONS } from './file-types';

type BmrbValidationState = 'idle' | 'validating' | 'valid';

interface BmrbEntryInfo {
  title: string;
  submitDate: string;
  releaseDate: string;
  authors: string;
}

interface FileRow {
  selected: boolean;
  name: string;
  size: number;
  fileType: string | null;
  /** Local blob, used to upload the file to the server. Absent on rows
   * restored from the backend (those are already uploaded). */
  file?: File;
  /** Server-assigned ordinal; set once the file has been uploaded so edits
   * (type/selection/removal) can be persisted and a re-process skips it. */
  ordinal?: number;
  /** Upload time as a naive UTC string ("YYYY-MM-DD HH:mm"); present on rows
   * restored from the backend, absent for a file just chosen this session. */
  uploadedAt?: string | null;
}

/** Outcome of the file requirement check for the selected deposition system. */
interface CheckResult {
  errors: string[];
  warnings: string[];
  recommendations: string[];
}

/** One row in the processing dialog (mirrors GET /api/progress task entries). */
interface ProgressTask {
  task: string;
  label: string;
  status: string | null;
  report_status?: string | null;
  report_summary?: string | null;
}

@Component({
  selector: 'app-upload',
  imports: [
    CommonModule,
    FormsModule,
    RouterLink,
    ButtonModule,
    CardModule,
    CheckboxModule,
    DialogModule,
    DividerModule,
    InputNumberModule,
    MessageModule,
    RadioButtonModule,
    SelectModule,
  ],
  templateUrl: './page.upload.html',
})
export class Upload implements OnDestroy {
  protected readonly TargetDepsys = TargetDepsys;

  private pageService = inject(PageService);
  private http = inject(HttpClient);
  private router = inject(Router);
  readonly state = this.pageService.pageState;

  /** Guards the one-shot previous-status fetch so it runs once per component. */
  private previousChecked = false;

  /** Guards the one-shot file-list restore so it runs once per component. */
  private filesFetched = false;

  constructor() {
    // Rebuild the uploaded-file list from the backend once the token is known
    // (covers in-app navigation back to this page and a full page refresh).
    // Files are persisted on selection, so the server is the source of truth.
    effect(() => {
      const token = this.state().tokenBase;
      if (token && !this.filesFetched) {
        this.filesFetched = true;
        this.loadUploadFiles(token);
      }
    });

    // Restore BMRB import section when the component is created and a related
    // BMRB ID is already present in the session state (page refresh / resume).
    effect(() => {
      const relatedBmrbId = this.state().relatedBmrbId;
      if (relatedBmrbId !== null && this.bmrbId() === null) {
        this.importBmrbEntry.set(true);
        void this.onBmrbIdChange(relatedBmrbId);
      }
    });

    // Once a conversion ID is known (a run has been started in this session,
    // including after a page refresh / resume), fetch the latest run's status
    // so the previous-upload banner reflects it. Skipped while the dialog is
    // already live from a fresh submit.
    effect(() => {
      const conversionId = this.state().conversionId;
      if (conversionId !== null && !this.previousChecked && !this.processing()) {
        this.previousChecked = true;
        this.checkPreviousStatus();
      }
    });

    // Auto-follow the live log: after each refresh re-renders, pin the view to
    // the latest line while the user is at the bottom (logFollow). Runs after
    // the DOM is committed, so scrollHeight reflects the new content.
    afterRenderEffect(() => {
      this.taskLog(); // re-run after each log refresh
      const el = this.logBox()?.nativeElement;
      if (el && this.logFollow) el.scrollTop = el.scrollHeight;
    });
  }

  ngOnDestroy(): void {
    this.pollSub?.unsubscribe();
    this.logSub?.unsubscribe();
  }

  /** Hidden once conversion ID is issued. */
  showSetupSection = computed(() => this.state().conversionId === null);

  /** Choose files is disabled after the session is locked or downloaded. */
  isLocked = computed(
    () =>
      this.state().lockedSession ||
      this.state().expiredSession ||
      this.state().downloaded ||
      !this.state().firstUpload,
  );

  /** Read-only once the results were downloaded (or the session expired): the
   * file-list selection checkboxes and remove buttons are then locked. */
  readOnly = computed(() => this.state().downloaded || this.state().expiredSession);

  /** The conversion results have been downloaded (drives the read-only notice). */
  downloaded = computed(() => this.state().downloaded);

  importBmrbEntry = signal(false);
  bmrbId = signal<number | null>(null);
  bmrbValidationState = signal<BmrbValidationState>('idle');
  bmrbEntryInfo = signal<BmrbEntryInfo | null>(null);
  bmrbLinkedPdbId = signal<string | null>(null);
  /** Non-null when an error dialog should be shown; cleared on dialog close. */
  bmrbErrorMessage = signal<string | null>(null);

  /** Name of a file the user typed as a CYANA restraint file despite a non-standard
   * extension; non-null shows the advisory (non-blocking) dialog (issue #124). */
  cyanaExtWarningFile = signal<string | null>(null);

  /** Controls the "which assigned chemical shifts are authoritative?" dialog. */
  bmrbShiftConflict = signal(false);

  /** True when a value is present but outside the 5-digit range (10000–99999). */
  isBmrbIdInvalidFormat = computed(() => {
    const id = this.bmrbId();
    return id !== null && (id < 10000 || id > 99999);
  });

  private validationVersion = 0;
  private readonly BMRB_API = 'https://api.bmrb.io/v2';

  rows = signal<FileRow[]>([]);

  /**
   * File extensions we refuse: tar archives and known compressed / binary
   * formats. Uploaded files must be plain text and uncompressed. Matched
   * case-insensitively against the trailing part of the file name.
   */
  private readonly FORBIDDEN_SUFFIXES = [
    '.tar',
    '.tar.gz',
    '.tgz',
    '.tar.bz2',
    '.tbz',
    '.tbz2',
    '.tar.xz',
    '.txz',
    '.tar.z',
    '.gz',
    '.gzip',
    '.bz2',
    '.xz',
    '.lz',
    '.lzma',
    '.zst',
    '.z',
    '.zip',
    '.7z',
    '.rar',
    '.cab',
    '.arj',
    '.ace',
  ];

  /**
   * Per-deposition-system file requirement check. Produces error, warning, and
   * recommendation messages displayed above the "Process selected files"
   * button. Errors and warnings block processing; recommendations are advisory.
   * NMR-data-specific conditions will be added here per target system.
   */
  checks = computed<CheckResult>(() => {
    const errors: string[] = [];
    const warnings: string[] = [];
    const recommendations: string[] = [];

    const rows = this.rows();
    const selected = rows.filter((r) => r.selected);

    // 1. No tar archives, compressed, or other binary files.
    const hasForbidden = rows.some((r) => {
      const lower = r.name.toLowerCase();
      return this.FORBIDDEN_SUFFIXES.some((s) => lower.endsWith(s));
    });
    if (hasForbidden) {
      errors.push('You cannot upload tar archive, compressed or other binary files.');
    }

    // 2. Every uploaded file must have a file type assigned.
    if (rows.some((r) => r.fileType === null)) {
      warnings.push('Please define the types for all files.');
    }

    // 3. Coordinate file: OneDep and Replacing-CS require exactly one active
    //    (selected) coordinate file (co-cif or co-pdb).
    const target = this.state().targetDepsys;
    const coordCount = selected.filter((r) => r.fileType?.startsWith('co-')).length;
    if (coordCount === 0 && (target === TargetDepsys.onedep || target === TargetDepsys.repl_cs)) {
      errors.push('Please provide/select one coordinate file.');
    } else if (coordCount > 1) {
      errors.push('Please select one coordinate file only.');
    }

    // 4. NMR unified data: at most one active (selected) nm-uni-* file is allowed.
    const uniCount = selected.filter((r) => r.fileType?.startsWith('nm-uni-')).length;
    if (uniCount > 1) {
      errors.push('You can upload a single NMR unified data file.');
    }

    // 5. Replacing-CS: requires exactly one NMR-STAR V3 unified data file
    //    (processed by OneDep); NEF is not supported.
    if (target === TargetDepsys.repl_cs) {
      const hasNef = selected.some((r) => r.fileType === 'nm-uni-nef');
      if (hasNef) {
        errors.push(
          'Only NMR-STAR format data file processed by OneDep can be uploaded, NEF is not supported.',
        );
      }
      const starCount = selected.filter((r) => r.fileType === 'nm-uni-str').length;
      if (starCount === 0) {
        errors.push('Please provide/select one NMR unified data file (NMR-STAR V3 format).');
      }
      // At least one assigned chemical shift file is mandatory (multiple allowed).
      const shiftCount = selected.filter((r) => r.fileType?.startsWith('nm-shi')).length;
      if (shiftCount === 0) {
        warnings.push('Please upload correct assigned chemical shifts in NMR-STAR V3 format.');
      }
      // Coordinate file should be PDBx/mmCIF, not legacy PDB.
      if (selected.some((r) => r.fileType === 'co-pdb')) {
        recommendations.push(
          'To preserve consistency between coordinates and NMR data, we strongly recommend uploading the coordinate file in PDBx/mmCIF format processed with OneDep.',
        );
      }
    }

    // 6. BMRBdep: at least one assigned chemical shift file is mandatory; a
    //    topology file is optional but at most one is accepted.
    if (target === TargetDepsys.bmrbdep) {
      const shiftCount = selected.filter(
        (r) => r.fileType?.startsWith('nm-uni-') || r.fileType?.startsWith('nm-shi'),
      ).length;
      if (shiftCount === 0) {
        warnings.push('Please upload at least one assigned chemical shift file.');
      }
      const topoCount = selected.filter(
        (r) => r.fileType?.startsWith('co-') || r.fileType?.startsWith('nm-aux-'),
      ).length;
      if (topoCount > 1) {
        errors.push('Please select only one topology file.');
      }
    }

    // 7. OneDep combined single file deposition is exclusive: a selected NMR unified data
    //    file (alongside coordinates) cannot be mixed with separated chemical
    //    shift, restraint, peak list, or topology files.
    if (target === TargetDepsys.onedep && uniCount > 0) {
      const hasSeparated = selected.some(
        (r) =>
          r.fileType?.startsWith('nm-shi') ||
          r.fileType?.startsWith('nm-res-') ||
          r.fileType?.startsWith('nm-pea-') ||
          r.fileType?.startsWith('nm-aux-'),
      );
      if (hasSeparated) {
        errors.push(
          'Combined single file deposition allows only the coordinate file and the NMR unified data file; separated chemical shift, restraint, peak list, or topology files are not allowed alongside it. FYI, if you wish to re-merge selected restraints into the NMR unified data, please select it as "Assigned chemical shifts (NMR-STAR V3 or NEF)"',
        );
      }
    }

    // 8. OneDep conventional separated file deposition (no NMR unified data file): requires
    //    assigned chemical shifts and at least one restraint file.
    if (target === TargetDepsys.onedep && uniCount === 0) {
      // Assigned chemical shifts are mandatory, unless a valid related BMRB ID
      // supplies them (downloaded from BMRB).
      const hasShifts = selected.some((r) => r.fileType?.startsWith('nm-shi'));
      const bmrbProvidesShifts = this.state().relatedBmrbId !== null;
      if (!hasShifts && !bmrbProvidesShifts) {
        errors.push(
          'Deposition of assigned chemical shifts is mandatory. Please upload them in NMR-STAR V3 format, or specify a valid related BMRB ID.',
        );
      }
      const hasRestraint = selected.some((r) => r.fileType?.startsWith('nm-res-'));
      if (!hasRestraint) {
        errors.push(
          'Deposition of NMR restraints is mandatory. Please upload each type of restraints in a separate file.',
        );
      }
      const hasPeak = selected.some((r) => r.fileType?.startsWith('nm-pea-'));
      if (!hasPeak) {
        recommendations.push('Deposition of spectral peak list is strongly encouraged.');
      }

      // Topology files are optional auxiliary data but strongly coupled with
      // their data type. When the coupled data file is present, exactly one
      // matching topology file is required; a topology file with no matching
      // data file is likewise rejected. AMBER/CHARMM/GROMACS pair a restraint
      // file with its topology; XEASY pairs its spectral peak list with the
      // .prot topology (nm-aux-xea).
      const TOPOLOGY_PAIRS = [
        {
          main: 'nm-res-amb',
          aux: 'nm-aux-amb',
          topo: 'AMBER topology file',
          mainKind: 'AMBER restraint',
        },
        {
          main: 'nm-res-cha',
          aux: 'nm-aux-cha',
          topo: 'CHARMM topology file',
          mainKind: 'CHARMM restraint',
        },
        {
          main: 'nm-res-gro',
          aux: 'nm-aux-gro',
          topo: 'GROMACS topology file',
          mainKind: 'GROMACS restraint',
        },
        {
          main: 'nm-pea-xea',
          aux: 'nm-aux-xea',
          topo: 'XEASY topology file (aka. prot)',
          mainKind: 'XEASY spectral peak list',
        },
      ];
      for (const { main, aux, topo, mainKind } of TOPOLOGY_PAIRS) {
        const mainCount = selected.filter((r) => r.fileType === main).length;
        const auxCount = selected.filter((r) => r.fileType === aux).length;
        if (mainCount > 0) {
          if (auxCount === 0) {
            errors.push(`Please upload one ${topo}.`);
          } else if (auxCount > 1) {
            errors.push(`Please select only one ${topo}.`);
          }
        } else if (auxCount > 0) {
          errors.push(`Please upload at least one ${mainKind} file.`);
        }
      }

      // Schrödinger/ASL is exceptional: its topology is a PDB-format file
      // (nm-aux-pdb). When the selected coordinate file is legacy PDB (co-pdb),
      // it already serves that purpose, so no separate topology is required.
      const hasSch = selected.some((r) => r.fileType === 'nm-res-sch');
      const coordIsLegacyPdb = selected.some((r) => r.fileType === 'co-pdb');
      if (hasSch && !coordIsLegacyPdb) {
        const pdbTopoCount = selected.filter((r) => r.fileType === 'nm-aux-pdb').length;
        if (pdbTopoCount === 0) {
          errors.push('Please upload one PDB topology file.');
        } else if (pdbTopoCount > 1) {
          errors.push('Please select only one PDB topology file.');
        }
      }
    }

    return { errors, warnings, recommendations };
  });

  /** Processing is allowed only when there are no errors and no warnings. */
  canProcess = computed(() => {
    const c = this.checks();
    return this.rows().length > 0 && c.errors.length === 0 && c.warnings.length === 0;
  });

  /** True once the user performs a file operation (upload, deletion, selection
   * or type change) in the current draft. Reset after each processing run. */
  private fileOpDone = signal(false);

  /** On re-upload (a run has already been processed, so a conversion ID exists),
   * the Process button stays disabled until the user changes the file set, to
   * avoid re-processing an identical input. The first run is unaffected. */
  requiresFileOp = computed(() => this.state().conversionId !== null && !this.fileOpDone());

  readonly depSystemOptions = [
    {
      label:
        'OneDep (<span class="italic underline">Conventional separated</span>: coordinates, assigned chemical shifts, NMR restraints) or (<span class="italic underline">Combined single</span>: coordinates, NMR unified data)',
      value: TargetDepsys.onedep,
    },
    {
      label:
        'OneDep (<span class="italic underline">Replacing CS</span>: coordinates processed by OneDep, NMR unified data processed by OneDep, correct assigned chemical shifts)',
      value: TargetDepsys.repl_cs,
    },
    {
      label: 'BMRBdep (<span class="italic underline">BMRB Only</span>: assigned chemical shifts)',
      value: TargetDepsys.bmrbdep,
    },
  ];

  // Canonical file-type catalogue lives in ./file-types (shared with the
  // summary page). Aliased here so the template keeps using FILE_TYPE_OPTIONS.
  protected readonly FILE_TYPE_OPTIONS = FILE_TYPE_OPTIONS;

  /**
   * Acceptable upload file types per target deposition system (exact value or
   * prefix match). Keep in sync with the file upload requirements cards.
   * - onedep : co-*, nm-uni-*, nm-shi, nm-pea-*, nm-res-*, nm-aux-*
   * - repl_cs: co-*, nm-uni-str, nm-shi
   * - bmrbdep: nm-uni-*, nm-shi, nm-shi-*, nm-aux-* (except nm-aux-xea), co-* (optional)
   *
   * The XEASY .prot file carries both topology and chemical shifts, so
   * nm-aux-xea and nm-shi-xea are the same file. To avoid a redundant menu
   * entry, nm-aux-xea is offered only under OneDep (where nm-shi-xea is not
   * accepted and the XEASY peak list needs a topology); elsewhere the file is
   * uploaded as nm-shi-xea.
   */
  private readonly DEPSYS_FILE_TYPES: Record<TargetDepsys, (value: string) => boolean> = {
    [TargetDepsys.onedep]: (v) =>
      v.startsWith('co-') ||
      v.startsWith('nm-uni-') ||
      v === 'nm-shi' ||
      v.startsWith('nm-pea-') ||
      v.startsWith('nm-res-') ||
      v.startsWith('nm-aux-'),
    [TargetDepsys.repl_cs]: (v) => v.startsWith('co-') || v === 'nm-uni-str' || v === 'nm-shi',
    [TargetDepsys.bmrbdep]: (v) =>
      v.startsWith('nm-uni-') ||
      v.startsWith('nm-shi') ||
      v.startsWith('nm-csp-') ||
      (v.startsWith('nm-aux-') && v !== 'nm-aux-xea') ||
      v.startsWith('co-'),
  };

  /**
   * File-name hints used to pre-populate the file-type select on upload, so a
   * recognised extension picks a sensible default and the user only has to
   * confirm. Keys are lower-cased extensions. The XEASY '.prot' file is
   * resolved per target in guessFileType() (topology vs chemical shifts), as are
   * '.str' and '.pdb' under bmrbdep ('nm-shi' / 'nm-aux-pdb'), and '.str' under
   * OneDep ('nm-shi' when another non-coordinate file is active, else 'nm-uni-str'), and
   * every guess is gated through DEPSYS_FILE_TYPES so a type that the current
   * deposition system does not accept is dropped (row left unselected).
   */
  private readonly EXT_FILE_TYPE: Record<string, string> = {
    rst: 'nm-res-amb',
    rest: 'nm-res-amb',
    amber: 'nm-res-amb',
    prmtop: 'nm-aux-amb',
    crd: 'nm-aux-cha',
    upl: 'nm-res-cya',
    lol: 'nm-res-cya',
    aco: 'nm-res-cya',
    upv: 'nm-res-cya',
    lov: 'nm-res-cya',
    cco: 'nm-res-cya',
    noa: 'nm-res-noa',
    asl: 'nm-res-sch',
    xpk: 'nm-pea-vie',
    peaks: 'nm-pea-xea',
    nef: 'nm-uni-nef',
    pdb: 'co-pdb',
    cif: 'co-cif',
  };

  /** Extensions CYANA defines for its restraint files (issue #124). */
  private readonly CYANA_RESTRAINT_EXTS = ['upl', 'lol', 'aco', 'rdc', 'pcs', 'upv', 'lov', 'cco'];

  /** True when the file name ends in a standard CYANA restraint extension (case-insensitive). */
  private hasCyanaExtension(name: string): boolean {
    const lower = name.toLowerCase();
    const dot = lower.lastIndexOf('.');
    return this.CYANA_RESTRAINT_EXTS.includes(dot >= 0 ? lower.slice(dot + 1) : '');
  }

  /** Whole file names (no extension) that map to a type — complete matches. */
  private readonly NAME_FILE_TYPE: Record<string, string> = {
    rst: 'nm-res-amb',
    prmtop: 'nm-aux-amb',
  };

  /**
   * Best-guess upload file type from a file name for the given target, or null
   * when there is no confident match (or the match is not acceptable for the
   * target). Extension / whole-name matching is case-insensitive.
   */
  private guessFileType(name: string, target: TargetDepsys, otherActive = false): string | null {
    const lower = name.toLowerCase();
    const dot = lower.lastIndexOf('.');
    const ext = dot >= 0 ? lower.slice(dot + 1) : '';
    let value: string | undefined = this.EXT_FILE_TYPE[ext] ?? this.NAME_FILE_TYPE[lower];
    const isNmrDataStr =
      lower.includes('nmr-data-str') ||
      lower.endsWith('nmr-data.str') ||
      lower.endsWith('nmr_data.str') ||
      lower.endsWith('nmr-data.cif') ||
      lower.endsWith('nmr_data.cif');
    const isNmrDataNef = lower.includes('nmr-data-nef');
    // Converted NMR unified data files carry the format in the file name; this
    // takes precedence over the extension (e.g. a renamed file).
    if (isNmrDataNef) value = 'nm-uni-nef';
    else if (isNmrDataStr) value = 'nm-uni-str';
    else if (lower.includes('_model') && lower.includes('.cif.')) value = 'co-cif';
    else if (lower.includes('_model') && lower.includes('.pdb.')) value = 'co-pdb';
    else if (lower.includes('_cs') && lower.includes('.str.')) value = 'nm-shi';
    else if (lower.includes('_mr') && lower.includes('.amber.')) value = 'nm-res-amb';
    else if (lower.includes('_mr') && lower.includes('.aria.')) value = 'nm-res-ari';
    else if (lower.includes('_mr') && lower.includes('.biosym.')) value = 'nm-res-bio';
    else if (lower.includes('_mr') && lower.includes('.charmm.')) value = 'nm-res-cha';
    else if (lower.includes('_mr') && lower.includes('.cyana.')) value = 'nm-res-cya';
    else if (lower.includes('_mr') && lower.includes('.dynamo.')) value = 'nm-res-dyn';
    else if (lower.includes('_mr') && lower.includes('.gromacs.')) value = 'nm-res-gro';
    else if (lower.includes('_mr') && lower.includes('.isd.')) value = 'nm-res-isd';
    else if (lower.includes('_mr') && lower.includes('.rosetta.')) value = 'nm-res-ros';
    else if (lower.includes('_mr') && lower.includes('.schrodinger.')) value = 'nm-res-sch';
    else if (lower.includes('_mr') && lower.includes('.sybyl.')) value = 'nm-res-syb';
    else if (lower.includes('_mr') && (lower.includes('.xplor-nih.') || lower.includes('.xplor.')))
      value = 'nm-res-xpl';
    else if (lower.includes('_nmr-peaks') && lower.includes('.dat.')) value = 'nm-pea-any';
    // XEASY .prot carries topology (OneDep) or chemical shifts (elsewhere).
    if (ext === 'prot') value = target === TargetDepsys.onedep ? 'nm-aux-xea' : 'nm-shi-xea';
    // OneDep and '.str' extension: assigned chemical shifts ('nm-shi') when any
    // other non-coordinate file is active, otherwise NMR unified data. Converted
    // 'nmr-data' names stay 'nm-uni-str'.
    if (ext === 'str' && target === TargetDepsys.onedep && !isNmrDataStr)
      value = otherActive ? 'nm-shi' : 'nm-uni-str';
    // OneDep and '.nef' extension: assigned chemical shifts ('nm-shi') when any
    // other non-coordinate file is active, otherwise NMR unified data ('nm-uni-nef')
    if (ext === 'nef' && target === TargetDepsys.onedep && !isNmrDataNef && otherActive)
      value = 'nm-shi';
    // non-OneDep (bmrbdep or repl_cs): '.str' indicates 'nm-shi'; '.nef' indicates 'nm-shi'
    // when any other non-coordinate file is active. Converted 'nmr-data' names keep their
    // unified type ('nm-uni-str' / 'nm-uni-nef').
    if (target !== TargetDepsys.onedep) {
      if (ext === 'str' && !isNmrDataStr) value = 'nm-shi';
      if (ext === 'nef' && !isNmrDataNef && otherActive) value = 'nm-shi';
    }
    // bmrbdep and '.pdb' extension indicates topology ('nm-aux-pdb'), not coordinates.
    if (ext === 'pdb' && target === TargetDepsys.bmrbdep) value = 'nm-aux-pdb';
    if (!value) return null;
    return this.DEPSYS_FILE_TYPES[target](value) ? value : null;
  }

  /**
   * Menu sub-groups for the file-type select, in display order. The value
   * prefixes are mutually exclusive; 'nm-shi' covers both 'nm-shi' and 'nm-shi-*'.
   */
  private readonly FILE_TYPE_GROUPS: { label: string; match: (value: string) => boolean }[] = [
    { label: 'Coordinates', match: (v) => v.startsWith('co-') },
    { label: 'NMR unified data', match: (v) => v.startsWith('nm-uni-') },
    { label: 'Assigned chemical shifts', match: (v) => v.startsWith('nm-shi') },
    { label: 'Perturbed chemical shifts', match: (v) => v.startsWith('nm-csp-') },
    { label: 'NMR restraints', match: (v) => v.startsWith('nm-res-') },
    { label: 'Topology', match: (v) => v.startsWith('nm-aux-') },
    { label: 'Spectral peak lists', match: (v) => v.startsWith('nm-pea-') },
  ];

  /** Drop the redundant category prefix, keeping the in-parentheses descriptor
   * (greedy to the last ')', so nested parens are preserved). */
  private shortLabel(label: string): string {
    const m = label.match(/^[^(]*\((.*)\)\s*$/);
    return m ? m[1] : label;
  }

  /**
   * File type options for the current target deposition system, grouped under
   * the category headers with shortened item labels; empty groups are omitted.
   */
  fileTypeOptions = computed(() => {
    const allowed = this.DEPSYS_FILE_TYPES[this.state().targetDepsys];
    return this.FILE_TYPE_GROUPS.map((g) => ({
      label: g.label,
      items: this.FILE_TYPE_OPTIONS.filter((opt) => g.match(opt.value) && allowed(opt.value)).map(
        (opt) => {
          const short = this.shortLabel(opt.label);
          // Item list shows the short label; the closed select shows the
          // '{group} - {short}' selected label (e.g. 'Coordinates - PDBx/mmCIF format').
          return {
            label: `\u00A0\u00A0• ${short}`,
            selectedLabel: `${g.label} - ${short}`,
            value: opt.value,
          };
        },
      ),
    })).filter((g) => g.items.length > 0);
  });

  setTargetDepsys(value: TargetDepsys): void {
    this.pageService.pageState.update((prev) => ({ ...prev, targetDepsys: value }));
    // Clear any assigned file types no longer acceptable for the new target system.
    const allowed = this.DEPSYS_FILE_TYPES[value];
    const cleared = this.rows().filter(
      (r) => r.fileType && !allowed(r.fileType) && r.ordinal != null,
    );
    this.rows.update((prev) =>
      prev.map((r) => (r.fileType && !allowed(r.fileType) ? { ...r, fileType: null } : r)),
    );
    for (const r of cleared) this.patchRow(r.ordinal!, { file_type: null });
    if (value === TargetDepsys.bmrbdep) {
      this.importBmrbEntry.set(false);
      this.resetBmrbValidation();
    }
    this.persistDepsys(value, this.state().relatedBmrbId);
  }

  onImportBmrbChange(value: boolean): void {
    this.importBmrbEntry.set(value);
    if (!value) {
      this.resetBmrbValidation();
      this.persistDepsys(this.state().targetDepsys, null);
    }
  }

  onBmrbIdChange(value: number | null): void {
    this.bmrbId.set(value);
    this.bmrbEntryInfo.set(null);
    this.bmrbLinkedPdbId.set(null);

    if (value !== null && value >= 10000 && value <= 99999) {
      void this.validateBmrbId(value);
    } else if (value !== null && value > 99999) {
      // 6+ digits cannot be a valid BMRB ID
      this.bmrbErrorMessage.set('BMRB ID (> 5 digits) is invalid.');
      this.pageService.pageState.update((prev) => ({ ...prev, relatedBmrbId: null }));
    } else {
      this.bmrbValidationState.set('idle');
      this.pageService.pageState.update((prev) => ({ ...prev, relatedBmrbId: null }));
    }
  }

  onBmrbIdBlur(): void {
    const value = this.bmrbId();
    if (value !== null && value >= 1 && value <= 9999) {
      // Field lost focus with a 1–4 digit value — not a valid BMRB ID
      this.bmrbErrorMessage.set(
        'BMRB ID is outdated and unsuitable for associating with any PDB IDs.',
      );
      this.pageService.pageState.update((prev) => ({ ...prev, relatedBmrbId: null }));
    }
  }

  private resetBmrbValidation(): void {
    this.bmrbId.set(null);
    this.bmrbValidationState.set('idle');
    this.bmrbEntryInfo.set(null);
    this.bmrbLinkedPdbId.set(null);
    this.bmrbErrorMessage.set(null);
    this.pageService.pageState.update((prev) => ({ ...prev, relatedBmrbId: null }));
  }

  private async validateBmrbId(id: number): Promise<void> {
    const version = ++this.validationVersion;
    this.bmrbValidationState.set('validating');

    try {
      // Step 1: Confirm the entry exists in the macromolecule database
      const entryList = await firstValueFrom(
        this.http
          .get<unknown[]>(`${this.BMRB_API}/list_entries?database=macromolecules`)
          .pipe(timeout(10_000)),
      );
      if (version !== this.validationVersion) return;

      if (!entryList.some((e) => Number(e) === id)) {
        this.bmrbErrorMessage.set(
          'BMRB ID does not exist or is not publicly available yet. If you are the legitimate entry author, please ask BMRB annotator for information regarding the entry status.',
        );
        this.pageService.pageState.update((prev) => ({ ...prev, relatedBmrbId: null }));
        return;
      }

      // Step 2: Reject if the entry already has an exact PDB ID link
      const pdbLinks = await firstValueFrom(
        this.http
          .get<
            { pdb_id?: string; match_type: string }[]
          >(`${this.BMRB_API}/search/get_pdb_ids_from_bmrb_id/${id}`)
          .pipe(timeout(10_000)),
      );
      if (version !== this.validationVersion) return;

      const exact = pdbLinks.find((item) => item.match_type === 'Exact');
      if (exact) {
        this.bmrbLinkedPdbId.set(exact.pdb_id ?? 'unknown');
        this.bmrbErrorMessage.set(
          `BMRB ID has already been associated with PDB ID: ${exact.pdb_id ?? 'unknown'}. It is not possible to break the existing one-to-one entry relationship between BMRB and PDB`,
        );
        this.pageService.pageState.update((prev) => ({ ...prev, relatedBmrbId: null }));
        return;
      }

      // Step 3: Fetch title, submission date, release date, and author list in parallel
      const [titleResp, submitDateResp, releaseDateResp, authorsResp] = await Promise.all([
        firstValueFrom(
          this.http
            .get<Record<string, unknown>>(`${this.BMRB_API}/entry/${id}?tag=Entry.Title`)
            .pipe(timeout(10_000)),
        ),
        firstValueFrom(
          this.http
            .get<Record<string, unknown>>(`${this.BMRB_API}/entry/${id}?tag=Entry.Submission_date`)
            .pipe(timeout(10_000)),
        ),
        firstValueFrom(
          this.http
            .get<
              Record<string, unknown>
            >(`${this.BMRB_API}/entry/${id}?tag=Entry.Original_release_date`)
            .pipe(timeout(10_000)),
        ),
        firstValueFrom(
          this.http
            .get<Record<string, unknown>>(`${this.BMRB_API}/entry/${id}?loop=Entry_author`)
            .pipe(timeout(10_000)),
        ),
      ]);
      if (version !== this.validationVersion) return;

      this.bmrbEntryInfo.set({
        title: this.extractScalar(titleResp, id, 'Entry.Title'),
        submitDate: this.extractScalar(submitDateResp, id, 'Entry.Submission_date'),
        releaseDate: this.extractScalar(releaseDateResp, id, 'Entry.Original_release_date'),
        authors: this.extractAuthors(authorsResp, id),
      });
      this.bmrbValidationState.set('valid');
      this.pageService.pageState.update((prev) => ({
        ...prev,
        relatedBmrbId: id,
      }));
      this.persistDepsys(this.state().targetDepsys, id);
    } catch (err) {
      if (version !== this.validationVersion) return;
      this.bmrbErrorMessage.set(
        err instanceof TimeoutError
          ? 'BMRB API timeout error. Please try again later or contact us if you would like further investigation'
          : 'BMRB ID is invalid.',
      );
      this.pageService.pageState.update((prev) => ({
        ...prev,
        relatedBmrbId: null,
      }));
    }
  }

  /**
   * Extract a scalar value from a BMRB API tag response.
   * Actual format: { "<id>": { "Saveframe.Tag": ["value", ...] } }
   */
  private extractScalar(response: Record<string, unknown>, id: number, tagKey: string): string {
    const entry = (response[id] ?? response[String(id)]) as Record<string, unknown[]> | undefined;
    const values = entry?.[tagKey];
    return String(values?.[0] ?? '').trim();
  }

  /**
   * Build a formatted author list from a BMRB API loop response.
   * Actual format: { "<id>": { "Entry_author": [{ "tags": [...], "data": [[...], ...] }] } }
   * Column positions are mapped from "tags"; "." means null in NMR-STAR format.
   */
  private extractAuthors(response: Record<string, unknown>, id: number): string {
    const entry = (response[id] ?? response[String(id)]) as Record<string, unknown> | undefined;
    const loopArr = entry?.['Entry_author'] as { tags: string[]; data: string[][] }[] | undefined;
    if (!loopArr?.length) return '';

    const { tags = [], data = [] } = loopArr[0];
    const familyIdx = tags.indexOf('Family_name');
    const givenIdx = tags.indexOf('Given_name');
    if (familyIdx === -1) return '';

    return data
      .map((row) => {
        const familyRaw = row[familyIdx] ?? '';
        const givenRaw = givenIdx !== -1 ? (row[givenIdx] ?? '') : '';
        const family = familyRaw !== '.' ? familyRaw : '';
        const given = givenRaw !== '.' ? givenRaw : '';
        const initial = given ? given.charAt(0) : '';
        return initial ? `${family} ${initial}.` : family;
      })
      .filter(Boolean)
      .join(', ');
  }

  /** Close the BMRB error dialog, clear the input, and select "No". */
  onBmrbErrorClose(): void {
    this.bmrbErrorMessage.set(null);
    this.onImportBmrbChange(false);
  }

  private persistDepsys(depsys: TargetDepsys, relatedBmrbId: number | null): void {
    const token = this.state().tokenBase;
    if (!token) return;
    this.http
      .patch(API_URL + 'session', {
        token,
        target_depsys: TargetDepsys[depsys],
        related_bmrb_id: relatedBmrbId,
      })
      .subscribe({
        error: (err) => console.error('Failed to save deposition system', err),
      });
  }

  /** Rebuild the row list from the backend working set (GET /api/upload_files).
   * Restored rows carry their server ordinal but no local blob. */
  private loadUploadFiles(token: string): void {
    this.http
      .get<{
        files: {
          ordinal: number;
          original_name: string;
          file_size: number;
          file_type: string | null;
          selected: boolean;
          uploaded_at: string | null;
        }[];
      }>(API_URL + 'upload_files', { params: { token } })
      .subscribe({
        next: (res) =>
          this.rows.set(
            (res.files ?? []).map((f) => ({
              selected: f.selected,
              name: f.original_name,
              size: f.file_size,
              fileType: f.file_type,
              ordinal: f.ordinal,
              uploadedAt: f.uploaded_at,
            })),
          ),
        error: (err) => console.error('Failed to load upload files', err),
      });
  }

  /** Persist a type/selection change for an already-uploaded row. */
  private patchRow(
    ordinal: number,
    changes: { file_type?: string | null; selected?: boolean },
  ): void {
    const token = this.state().tokenBase;
    if (!token) return;
    this.http.patch(API_URL + 'upload', { token, ordinal, ...changes }).subscribe({
      error: (err) => console.error('Failed to update upload file', err),
    });
  }

  /** Add chosen files to the table, then upload each immediately so the working
   * set survives navigation and page refresh. The server ordinal tags each row
   * on success; a failed upload removes the row and surfaces the error. */
  async onFilesChosen(event: Event): Promise<void> {
    const input = event.target as HTMLInputElement;
    if (!input.files?.length) return;
    const token = this.state().tokenBase;
    const target = this.state().targetDepsys;
    const files = Array.from(input.files);
    // Whether another active (selected) non-coordinate file exists — rows already
    // in the table plus the other files of this batch — steers the '.str' guess.
    const isCoord = (t: string | null | undefined) => !!t?.startsWith('co-');
    const existingActive = this.rows().some((r) => r.selected && !isCoord(r.fileType));
    const batchNonCoord = files.map((f) => !isCoord(this.guessFileType(f.name, target)));
    const added: FileRow[] = files.map((f, i) => ({
      selected: true,
      name: f.name,
      size: f.size,
      fileType: this.guessFileType(
        f.name,
        target,
        existingActive || batchNonCoord.some((nc, j) => nc && j !== i),
      ),
      file: f,
    }));
    this.rows.update((prev) => [...prev, ...added]);
    this.fileOpDone.set(true);
    input.value = '';
    if (!token) return;

    for (const row of added) {
      try {
        const form = new FormData();
        form.append('token', token);
        if (row.fileType) form.append('file_type', row.fileType);
        form.append('file', row.file!, row.name);
        const res = await firstValueFrom(
          this.http.post<{ ordinal: number }>(API_URL + 'upload', form),
        );
        // Match by object reference: indices may shift if a row is removed mid-upload.
        this.rows.update((prev) =>
          prev.map((r) => (r === row ? { ...r, ordinal: res.ordinal } : r)),
        );
      } catch (err) {
        this.rows.update((prev) => prev.filter((r) => r !== row));
        this.submitError.set(
          `Failed while uploading "${row.name}": ${this.describeHttpError(err)}`,
        );
        console.error('Upload failed', err);
      }
    }
  }

  setSelected(index: number, value: boolean): void {
    const row = this.rows()[index];
    this.rows.update((prev) => prev.map((r, i) => (i === index ? { ...r, selected: value } : r)));
    this.fileOpDone.set(true);
    if (row?.ordinal != null) this.patchRow(row.ordinal, { selected: value });
  }

  setFileType(index: number, value: string): void {
    const row = this.rows()[index];
    this.rows.update((prev) => prev.map((r, i) => (i === index ? { ...r, fileType: value } : r)));
    this.fileOpDone.set(true);
    if (row?.ordinal != null) this.patchRow(row.ordinal, { file_type: value });
    // Advisory only: the choice stands and uploading continues.
    if (value === 'nm-res-cya' && row && !this.hasCyanaExtension(row.name))
      this.cyanaExtWarningFile.set(row.name);
  }

  removeRow(index: number): void {
    const row = this.rows()[index];
    this.rows.update((prev) => prev.filter((_, i) => i !== index));
    this.fileOpDone.set(true);
    const token = this.state().tokenBase;
    if (token && row?.ordinal != null) {
      this.http.delete(API_URL + 'upload', { body: { token, ordinal: row.ordinal } }).subscribe({
        error: (err) => console.error('Failed to delete upload file', err),
      });
    }
  }

  formatSize(bytes: number): string {
    if (bytes === 0) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB'];
    const i = Math.floor(Math.log(bytes) / Math.log(1024));
    return `${(bytes / Math.pow(1024, i)).toFixed(2)} ${units[i]}`;
  }

  /**
   * OneDep conventional separated file deposition mode only: a valid related BMRB ID supplies assigned
   * chemical shifts, but the user has also selected their own chemical-shift
   * file(s). Only the user can say which is authoritative. Combined single file mode (a
   * selected nm-uni-* file) ignores the BMRB ID, so there is no conflict.
   */
  private hasShiftConflict(): boolean {
    if (this.state().targetDepsys !== TargetDepsys.onedep) return false;
    if (this.state().relatedBmrbId === null) return false;
    const selected = this.rows().filter((r) => r.selected);
    if (selected.some((r) => r.fileType?.startsWith('nm-uni-'))) return false;
    return selected.some((r) => r.fileType?.startsWith('nm-shi'));
  }

  processFiles(): void {
    if (this.hasShiftConflict()) {
      this.bmrbShiftConflict.set(true);
      return;
    }
    this.submitProcessing();
  }

  /** BMRB archive chosen: deselect the user's own chemical-shift files so the
   * BMRB-downloaded shifts are the sole source, then process. */
  useBmrbShifts(): void {
    const deselected = this.rows().filter(
      (r) => r.fileType?.startsWith('nm-shi') && r.selected && r.ordinal != null,
    );
    this.rows.update((prev) =>
      prev.map((r) => (r.fileType?.startsWith('nm-shi') ? { ...r, selected: false } : r)),
    );
    for (const r of deselected) this.patchRow(r.ordinal!, { selected: false });
    this.bmrbShiftConflict.set(false);
    this.submitProcessing();
  }

  /** Own file chosen: keep the selection; the backend then skips the BMRB
   * download because a user chemical-shift file remains selected. */
  useOwnShifts(): void {
    this.bmrbShiftConflict.set(false);
    this.submitProcessing();
  }

  /** True while files are being uploaded and the run is being triggered. */
  submitting = signal(false);
  /** Non-null when upload/trigger failed; surfaced as an error message. */
  submitError = signal<string | null>(null);

  /**
   * Commit the current upload state and trigger the conversion workflow. Files
   * are uploaded on selection (see onFilesChosen), so every row normally
   * already carries an ordinal; the loop below is a defensive fallback that
   * uploads any row whose earlier upload failed before the run is triggered. On
   * success the progress dialog opens and polls /api/progress for the new run.
   */
  private async submitProcessing(): Promise<void> {
    const token = this.state().tokenBase;
    if (!token || this.submitting()) return;
    this.submitError.set(null);
    this.submitting.set(true);
    // Tracks the operation in flight so a failure can name the exact step
    // (which file upload, or the conversion trigger) in the error message.
    let step = 'starting processing';
    try {
      const rows = this.rows();
      for (let i = 0; i < rows.length; i++) {
        const row = rows[i];
        if (!row.selected || row.ordinal != null || !row.fileType || !row.file) continue;
        step = `uploading "${row.name}"`;
        const form = new FormData();
        form.append('token', token);
        form.append('file_type', row.fileType);
        form.append('file', row.file, row.name);
        const res = await firstValueFrom(
          this.http.post<{ ordinal: number }>(API_URL + 'upload', form),
        );
        // Tag the row with its server ordinal so re-processing skips it.
        this.rows.update((prev) =>
          prev.map((r, idx) => (idx === i ? { ...r, ordinal: res.ordinal } : r)),
        );
      }

      step = 'starting conversion';
      const res = await firstValueFrom(
        this.http.post<{ conversion_id: number; run_number: number }>(API_URL + 'process', {
          token,
        }),
      );
      this.pageService.pageState.update((prev) => ({
        ...prev,
        conversionId: res.conversion_id,
        // A new run supersedes any prior approval (the backend also resets
        // session.approved), so the summary's acknowledgment checkboxes start
        // unchecked (opt-out) rather than inheriting the previous run's approval.
        approved: false,
      }));
      // Re-disable Process until the next file change (re-upload requires an edit).
      this.fileOpDone.set(false);
      this.submitting.set(false);
      this.openProgress();
    } catch (err) {
      this.submitting.set(false);
      const detail = this.describeHttpError(err);
      this.submitError.set(`Failed while ${step}: ${detail}`);
      console.error(`Processing failed while ${step}`, err);
    }
  }

  /**
   * Build a debugging-friendly description of a failed HTTP call: the backend's
   * JSON error message when present, otherwise the HTTP status, a connection
   * diagnosis for status 0, or a snippet of a non-JSON (e.g. HTML 500) body.
   */
  private describeHttpError(err: unknown): string {
    if (err instanceof TimeoutError) return 'the request timed out';
    if (err instanceof HttpErrorResponse) {
      const status = err.status ? `HTTP ${err.status} ${err.statusText}`.trim() : null;
      const body = err.error;
      // Backend errors are { error: '<message>' }; surface that as the primary text.
      if (body && typeof body === 'object' && typeof body.error === 'string') {
        return status ? `${body.error} (${status})` : body.error;
      }
      // Network/connection failure: no response was received at all.
      if (err.status === 0) {
        return 'could not reach the server (network or connection error)';
      }
      // Non-JSON response body (HTML error page, plain text): include a snippet.
      if (typeof body === 'string' && body.trim()) {
        const snippet = body.trim().slice(0, 300);
        return status ? `${status} — ${snippet}` : snippet;
      }
      return status ?? err.message ?? 'unknown HTTP error';
    }
    if (err instanceof Error) return err.message;
    return String(err);
  }

  // ── Processing progress dialog ───────────────────────────────────────────────
  processing = signal(false);
  progressTasks = signal<ProgressTask[]>([]);
  /** Tasks shown in the dialog. BMRBdep treats the coordinate file as optional; without
   * one the flow skips coordinate conversion (no log), so its row is hidden there. */
  visibleProgressTasks = computed<ProgressTask[]>(() => {
    const tasks = this.progressTasks();
    const hideModel =
      this.state().targetDepsys === TargetDepsys.bmrbdep &&
      !this.rows().some((r) => r.selected && r.fileType?.startsWith('co-'));
    return hideModel ? tasks.filter((t) => t.task !== 'convert_model') : tasks;
  });
  progressDone = signal(false);
  /** Dialog state: in-flight while running, then the finished run's outcome — the
   * same dialog is reused to review a completed run, so title/caption must follow. */
  progressOutcome = computed<'processing' | 'success' | 'failed'>(() =>
    this.progressDone() ? this.computeOutcome(this.progressTasks()) : 'processing',
  );
  progressTitle = computed(() => {
    switch (this.progressOutcome()) {
      case 'success':
        return 'Conversion complete';
      case 'failed':
        return 'Conversion failed';
      default:
        return 'Processing…';
    }
  });
  progressCaption = computed(() => {
    switch (this.progressOutcome()) {
      case 'success':
        return 'Your files have been converted. You can view the detailed report on the Upload summary page.';
      case 'failed':
        return 'The conversion did not complete successfully. Review the task logs below and check the error(s) reported on the Upload summary page.';
      default:
        return 'Your files are being converted. This can take several minutes — you may keep this dialog open to follow the progress.';
    }
  });
  expandedTask = signal<string | null>(null);
  taskLog = signal<string>('');
  /** The expanded log's scroll container (only one is rendered at a time). */
  private logBox = viewChild<ElementRef<HTMLElement>>('logBox');
  /** While true, keep the log pinned to the latest line; set false when the
   * user scrolls up, true again when they scroll back to the bottom. */
  private logFollow = true;
  /** While true, the dialog auto-expands and tails the currently-running task's
   * log; turned off once the user manually toggles a log. */
  private autoLog = true;
  /** Outcome of the latest run, driving the previous-upload status banner. */
  previousStatus = signal<'processing' | 'success' | 'failed' | null>(null);
  /** True when the dialog was opened to inspect a previous run (via the
   * banner): suppresses the auto-navigate-on-success behaviour. */
  private inspecting = signal(false);
  private pollSub?: Subscription;
  private logSub?: Subscription;

  /** Classify a finished run from its task statuses: a task failure or a
   * blocking NMR report (report_status === 'Error') is a failure; otherwise
   * the run succeeded. */
  private computeOutcome(tasks: ProgressTask[]): 'success' | 'failed' {
    const nmr = tasks.find((t) => t.task === 'convert_nmr_data');
    const failed = tasks.some((t) => t.status === 'failed');
    const blocked = nmr?.report_status === 'Error';
    return failed || blocked ? 'failed' : 'success';
  }

  /** One-shot fetch of the latest run's status to drive the banner on load. */
  private checkPreviousStatus(): void {
    const token = this.state().tokenBase;
    if (!token || this.state().conversionId === null) return;
    this.http
      .get<{
        tasks: ProgressTask[];
        done: boolean;
      }>(API_URL + 'progress', { params: { token } })
      .subscribe({
        next: (res) => {
          const tasks = res.tasks ?? [];
          this.progressTasks.set(tasks);
          this.progressDone.set(res.done);
          this.previousStatus.set(res.done ? this.computeOutcome(tasks) : 'processing');
        },
        error: (err) => console.error('Failed to load previous status', err),
      });
  }

  /** Re-open the dialog to inspect the previous run's status and logs (from
   * the banner) without auto-navigating away on success. */
  reopenProgress(): void {
    this.openProgress(true);
  }

  /** Open the dialog and poll task progress (~2.5s) until all tasks finish.
   * When `inspect` is set the dialog stays open on success instead of
   * navigating to the summary (used when reviewing a previous run). */
  private openProgress(inspect = false): void {
    const token = this.state().tokenBase;
    if (!token) return;
    this.inspecting.set(inspect);
    this.processing.set(true);
    this.progressDone.set(false);
    this.expandedTask.set(null);
    this.taskLog.set('');
    this.autoLog = true;
    this.pollSub?.unsubscribe();
    this.pollSub = timer(0, 2500)
      .pipe(
        switchMap(() =>
          this.http.get<{ tasks: ProgressTask[]; done: boolean }>(API_URL + 'progress', {
            params: { token },
          }),
        ),
      )
      .subscribe({
        next: (res) => {
          const tasks = res.tasks ?? [];
          this.progressTasks.set(tasks);
          // Auto-tail the running task's log (or the failed one once finished),
          // unless the user has taken manual control of the log view.
          if (this.autoLog) {
            const focus = res.done
              ? tasks.find((t) => t.status === 'failed')
              : tasks.find((t) => t.status === 'processing');
            if (focus && this.expandedTask() !== focus.task) this.showLog(focus.task);
          }
          if (res.done) {
            this.progressDone.set(true);
            this.pollSub?.unsubscribe();
            const outcome = this.computeOutcome(res.tasks ?? []);
            this.previousStatus.set(outcome);
            // Genuine success → close and transfer to the Upload summary tab.
            // A failure / blocking report, or inspect mode → keep the dialog
            // open with the logs.
            if (outcome === 'success' && !this.inspecting()) {
              this.closeProgress();
              this.router.navigate(['/summary'], { queryParamsHandling: 'preserve' });
            }
          }
        },
        error: (err) => console.error('Failed to poll progress', err),
      });
  }

  /** Close the dialog and stop all polling. */
  closeProgress(): void {
    this.processing.set(false);
    this.inspecting.set(false);
    this.pollSub?.unsubscribe();
    this.logSub?.unsubscribe();
    // Leave the banner reflecting the finished run's outcome.
    if (this.progressDone()) {
      this.previousStatus.set(this.computeOutcome(this.progressTasks()));
    }
  }

  /** Expand a task's log and tail it live (~2.5s) until the run is done. */
  private showLog(task: string): void {
    this.logSub?.unsubscribe();
    this.expandedTask.set(task);
    this.taskLog.set('');
    this.logFollow = true; // each freshly opened log starts pinned to the latest line
    const token = this.state().tokenBase;
    if (!token) return;
    this.logSub = timer(0, 2500)
      .pipe(
        switchMap(() =>
          this.http.get<{ text: string }>(API_URL + 'log', { params: { token, task } }),
        ),
      )
      .subscribe({
        next: (res) => {
          this.taskLog.set(res.text || '');
          if (this.progressDone()) this.logSub?.unsubscribe();
        },
        error: (err) => console.error('Failed to fetch log', err),
      });
  }

  /** User expand/collapse of a task's log; takes over from the auto-follow so it
   * no longer jumps to the running task. */
  toggleLog(task: string): void {
    this.autoLog = false;
    if (this.expandedTask() === task) {
      this.logSub?.unsubscribe();
      this.expandedTask.set(null);
      return;
    }
    this.showLog(task);
  }

  /** Track whether the user is following the tail: re-enable auto-scroll when
   * scrolled to the bottom, disable it the moment they scroll up. */
  onLogScroll(): void {
    const el = this.logBox()?.nativeElement;
    if (!el) return;
    // Treat "within a few px of the bottom" as at-bottom (sub-pixel / wrap tolerance).
    this.logFollow = el.scrollHeight - el.scrollTop - el.clientHeight <= 16;
  }

  /** PrimeNG icon class for a workflow task status. */
  taskIcon(status: string | null): string {
    switch (status) {
      case 'completed':
        return 'pi pi-check-circle text-teal-500';
      case 'processing':
        return 'pi pi-spin pi-spinner text-surface-500';
      case 'failed':
      case 'aborted':
        return 'pi pi-times-circle text-red-500';
      default:
        return 'pi pi-clock text-surface-300';
    }
  }

  /** Navigate to the summary page once user processed upload files. */
  proceedToSummary(): void {
    if (!this.progressDone()) return;
    this.router.navigate(['/summary'], { queryParamsHandling: 'preserve' });
  }
}
