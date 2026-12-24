import { Component, computed, inject, signal } from '@angular/core';
import { TitleCasePipe } from '@angular/common';
import { HttpErrorResponse } from '@angular/common/http';
import { Router } from '@angular/router';
import { TableModule } from 'primeng/table';
import { ButtonModule } from 'primeng/button';
import { MessageModule } from 'primeng/message';
import { TagModule } from 'primeng/tag';

import { AuthService, SessionRow } from './auth.service';
import { PageService } from './page.service';

/** Lists the signed-in user's sessions; annotators can toggle to every session
 * (opened via the audited token_admin). Each row reopens the session by putting
 * its token in the URL, which the existing pages restore. */
@Component({
  selector: 'app-sessions',
  imports: [TitleCasePipe, TableModule, ButtonModule, MessageModule, TagModule],
  templateUrl: './page.sessions.html',
})
export class Sessions {
  private auth = inject(AuthService);
  private pageService = inject(PageService);
  private router = inject(Router);

  isAdmin = this.auth.isAdmin;
  /** Conversion IDs needing attention (user: new reply; admin: awaiting reply). */
  unreadIds = this.auth.unreadIds;
  rows = signal<SessionRow[]>([]);
  scope = signal<string>('own');
  loading = signal(true);
  error = signal<string | null>(null);
  /** Conversion ID whose workspace zip is being fetched (annotator only). */
  downloadingId = signal<number | null>(null);
  downloadError = signal<string | null>(null);
  /** Rows per page; the paginator only appears once the list exceeds one page. */
  readonly pageSize = 25;
  paginate = computed(() => this.rows().length > this.pageSize);

  constructor() {
    this.load(false);
    this.auth.refreshUnread();
  }

  load(all: boolean) {
    this.loading.set(true);
    this.error.set(null);
    this.auth.listSessions(all ? 'all' : undefined).subscribe({
      next: (r) => {
        this.rows.set(r.sessions);
        this.scope.set(r.scope);
        this.loading.set(false);
      },
      error: () => {
        this.error.set('Could not load sessions.');
        this.loading.set(false);
      },
    });
  }

  /** Human-readable label for the target deposition system + workflow. */
  depsysLabel(code: string): string {
    return (
      {
        onedep: 'OneDep (new deposition)',
        repl_cs: 'OneDep (ongoing deposition)',
        bmrbdep: 'BMRBdep (new deposition)',
      }[code] ?? code
    );
  }

  /** Token to reopen a row: the user's own token, or (admin) the token_admin. */
  openToken(row: SessionRow): string {
    return row.token ?? row.token_admin ?? '';
  }

  /** Reopen a session by putting its token in the URL (existing pages restore it).
   * tokenValidation caches a single verdict with no key, so it must be dropped
   * here or tokenGuard would judge this token by the previously opened one's. */
  open(row: SessionRow): void {
    const token = this.openToken(row);
    if (!token) return;
    this.pageService.tokenValidation.set(null);
    this.router.navigate(['/info'], { queryParams: { token } });
  }

  /** Annotator: download the whole workspace of a row as <cid>_WHOLE.zip. */
  downloadWorkspace(row: SessionRow): void {
    const cid = row.conversion_id;
    if (cid === null || this.downloadingId() !== null) return;
    this.downloadingId.set(cid);
    this.downloadError.set(null);
    this.auth.downloadWorkspace(cid).subscribe({
      next: () => this.downloadingId.set(null),
      error: (err: HttpErrorResponse) => {
        this.downloadingId.set(null);
        this.downloadError.set(
          err.status === 404
            ? `Workspace not available for C_${cid}.`
            : `Could not download the workspace of C_${cid}.`,
        );
      },
    });
  }

  /** Leave the session held in memory and start a fresh one. Nothing is deleted —
   * the current session stays in this list; the new one is created (and owned by
   * the user) once they agree to the policies on the Instructions page. */
  newSession(): void {
    this.pageService.resetSession();
    this.router.navigate(['/info'], { fragment: 'consentCheck' });
  }

  shortDate(iso: string | null): string {
    return iso ? iso.slice(0, 10) : '';
  }
}
