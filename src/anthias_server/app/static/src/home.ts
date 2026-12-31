// Home page (Schedule Overview) client logic. Loaded by home.html as
// a deferred bundle alongside vendor.js, so window.flatpickr is
// guaranteed to exist by the time `requestAnimationFrame` fires the
// modal binding callback.

import type Alpine from 'alpinejs'
import type flatpickrLib from 'flatpickr'
import { German } from 'flatpickr/dist/l10n/de'
import { Esperanto } from 'flatpickr/dist/l10n/eo'
import type { CustomLocale } from 'flatpickr/dist/types/locale'
import type { Options as FlatpickrOptions } from 'flatpickr/dist/types/options'

import {
  appEdit,
  appsTab,
  type AppEditData,
  type AppsTabData,
  type EditAsset as AppEditAsset,
} from './apps'
import {
  type Chunk,
  chunkSizeFromMeta,
  needsChunking,
  planChunks,
} from './home/chunking'
import { bindPickerEscape } from './home/picker-escape'
import { uploadErrorMessage, type UploadFailure } from './home/upload-error'
import {
  currentLanguage,
  gettext,
  interpolate,
  pgettext,
} from './i18n'

declare global {
  interface Window {
    Alpine: typeof Alpine
    flatpickr: typeof flatpickrLib
    homeApp: () => HomeAppData
    appsTab: () => AppsTabData
    appEdit: (asset: AppEditAsset) => AppEditData
    fallbackCopyToClipboard: (text: string) => boolean
    bulkSucceeded: (event: Event) => boolean
  }
}

interface AssetEdit {
  asset_id: string
  name: string | null
  uri: string | null
  mimetype: string | null
  duration: number
  is_enabled: boolean
  nocache: boolean
  skip_asset_check: boolean
  skip_ssl_verify: boolean
  start_date_local: string
  end_date_local: string
  play_days_list: number[]
  play_time_from: string | null
  play_time_to: string | null
  touch_home?: boolean
  metadata?: {
    refresh_interval_s?: number
    headers?: Record<string, string>
    interactive?: boolean
    idle_timeout_s?: number
    allowed_sites?: string[]
  } | null
}

type UploadState = null | 'sending' | 'processing'

interface ToastStoreLike {
  push(
    kind: 'success' | 'error' | 'info',
    message: string,
    ttlMs?: number,
  ): number
}

// Said when a file is dropped on a page that is busy showing something
// else — an edit form, a preview, a delete prompt. Deliberately names
// the way forward rather than the refusal: the file is still on the
// operator's desktop and the gesture works a second later. A function
// rather than a constant so it is translated when shown, not at import.
function dropBlockedMessage(): string {
  return gettext('Close this dialog first, then drop your file to upload it.')
}

type SectionKey = 'active' | 'inactive'

interface HomeAppData {
  mode: 'add' | 'edit' | null
  // Which pane of the Add modal is showing, and the "From URL" tab's
  // input. Both live here rather than in a nested x-data on the modal
  // so openAdd() can reset them — and so a file dropped on the page can
  // open the modal straight onto the upload pane. Neither is reachable
  // from a child scope.
  tab: 'uri' | 'file' | 'apps'
  addUri: string
  editAsset: AssetEdit | null
  previewAsset: AssetEdit | null
  pendingDeleteId: string | null
  pendingDeleteName: string
  uploadState: UploadState
  uploadProgress: number
  uploadFileName: string
  uploadIndex: number
  uploadTotal: number
  // True while a file drag is anywhere over the window. Drives the
  // page-wide drop overlay AND the modal dropzone's highlight: a drop
  // lands in the same place wherever it is released, so one flag is
  // the honest thing to bind both to.
  pageDragActive: boolean
  // How many nested elements the drag is currently inside. dragenter
  // and dragleave fire once per element the pointer crosses, so
  // without a counter the overlay would blink off every time the drag
  // moved from one table row to the next.
  pageDragDepth: number
  // Bulk selection / actions (#3046)
  selectedIds: string[]
  visibleIds: Record<SectionKey, string[]>
  bulkEditOpen: boolean
  bulkDeleteOpen: boolean
  init(): void
  openAdd(): void
  openEdit(asset: AssetEdit): void
  openPreview(asset: AssetEdit): void
  openDelete(id: string, name: string): void
  closeModal(): void
  closePreview(): void
  closeDelete(): void
  closeBulkDelete(): void
  resetPageDrag(): void
  bindFlatpickr(): void
  uploadFiles(input: HTMLInputElement): Promise<void>
  dropFiles(event: DragEvent): void
  acceptsPageDrop(): boolean
  onPageDragEnter(event: DragEvent): void
  onPageDragOver(event: DragEvent): void
  onPageDragLeave(event: DragEvent): void
  onPageDrop(event: DragEvent): void
  uploadOne(url: string, csrf: string, file: File): Promise<UploadResult>
  sendUpload(opts: UploadRequest): Promise<RawUploadResponse>
  // Bulk selection helpers
  isSelected(id: string): boolean
  toggleSelect(id: string): void
  syncVisibleIds(activeIds: string[], inactiveIds: string[]): void
  sectionAllSelected(section: SectionKey): boolean
  sectionSomeSelected(section: SectionKey): boolean
  toggleSection(section: SectionKey, checked: boolean): void
  clearSelection(): void
  openBulkEdit(): void
  closeBulkEdit(): void
  onBulkDone(event: Event): void
}

// 'ok'       — file accepted and the asset row was created.
// 'rejected' — server reached, but it refused this file (HTTP 200 +
//              error toast, e.g. invalid type). The toast already
//              informed the user; the batch skips it and carries on.
// 'error'    — transport failure / non-2xx. Aborts the batch, and
//              carries the failure so the toast can say why — see
//              home/upload-error.
type UploadResult =
  | { status: 'ok' }
  | { status: 'rejected' }
  | { status: 'error'; failure: UploadFailure }

// One POST of an upload: the whole file, or one chunk of it.
// `sentBytes` is what preceded it, so progress reads against the
// whole file.
interface UploadRequest {
  url: string
  csrf: string
  body: Blob
  filename: string
  range?: string
  uploadId?: string
  sentBytes: number
  totalBytes: number
}

// One request's outcome, before it means anything. `status` is 0 when
// no response arrived at all. `bodySent` says the browser finished
// handing over the request body, which is what separates "the server
// never saw this chunk" from "the server may have acted on it".
interface RawUploadResponse {
  status: number
  text: string
  trigger: string | null
  bodySent: boolean
  // An expired session answers a 2xx carrying HX-Redirect rather than
  // a 302 an XHR would follow invisibly. Carried here because this
  // handler no longer classifies the response itself: without it the
  // chunk loop cannot see the header at all, and every file over the
  // chunk size would be dropped from the batch with the operator never
  // sent to sign in.
  redirect: string | null
}

// Chunking turns one request into dozens, so one dropped connection
// should not lose an upload the operator has been waiting on.
const CHUNK_RETRIES = 2
const CHUNK_RETRY_DELAY_MS = 500

// An expired session is not a failure of this upload, it is the end of
// the batch: every remaining file answers the same way. Navigating is
// what resolves it; the failure kind exists so a slow navigation still
// explains itself.
function followRedirect(res: RawUploadResponse): UploadResult | null {
  if (!res.redirect) return null
  window.location.href = res.redirect
  return { status: 'error', failure: { kind: 'auth' } }
}

// Resend only what might not fail again — a 4xx is the server's
// considered answer. Staging a chunk is idempotent, so anything that
// goes wrong there is safe to resend.
//
// The final chunk commits: the server renames the partial into place
// and only then answers, so once its body has gone out, neither a
// dropped socket nor a 5xx tells us whether the asset exists. Behind a
// proxy the lost-commit case usually arrives as a gateway 502 or 504
// rather than a socket error, so exempting only `status === 0` would
// leave the common shape of it being resent — into the 409 that says
// the upload cannot be resumed, for an upload that worked.
async function sendWithRetry(
  send: (opts: UploadRequest) => Promise<RawUploadResponse>,
  opts: UploadRequest,
  isFinal: boolean,
): Promise<RawUploadResponse> {
  for (let attempt = 0; ; attempt++) {
    const res = await send(opts)
    const mayHaveCommitted = isFinal && res.bodySent
    const retryable =
      !mayHaveCommitted &&
      (res.status === 0 || (res.status >= 500 && res.status !== 507))
    if (!retryable || attempt === CHUNK_RETRIES) return res
    await new Promise((r) => setTimeout(r, CHUNK_RETRY_DELAY_MS))
  }
}

// Decide what the response to a request that COMMITS means — the
// whole file on the single-shot path, or the last chunk of a split
// one. Both create the asset and answer afterwards, so both carry the
// same ambiguity when the answer does not arrive intact, and both go
// through here so neither can drift from the other.
function interpretFinalResponse(res: RawUploadResponse): UploadResult {
  const authFailure = followRedirect(res)
  if (authFailure) return authFailure
  const kind = fireToastFromHeader(res.trigger)
  // The server's own words where it gave any — the 409 that says to
  // check the asset list, the 507 that names the disk — beat anything
  // derivable from a status code.
  const message = jsonStringField(res.text, 'error')
  if (message) {
    return {
      status: 'error',
      failure: { kind: 'server', message, status: res.status },
    }
  }
  // The bytes went out and nothing intelligible came back: the asset
  // may already exist, so don't report a plain failure and don't send
  // the operator off to upload a second copy. A body that never
  // finished sending cannot have committed, so it falls through.
  if (res.bodySent && (res.status === 0 || res.status >= 500)) {
    return { status: 'error', failure: { kind: 'unconfirmed' } }
  }
  if (res.status === 0) {
    return { status: 'error', failure: { kind: 'network' } }
  }
  if (res.status < 200 || res.status >= 300) {
    // A proxy-generated 413 never reaches Django, so there is no
    // HX-Trigger toast to replay and the status is all there is.
    return { status: 'error', failure: { kind: 'http', status: res.status } }
  }
  // The server validates and may refuse a file with a 200 + error
  // toast (invalid type, missing file). Treat that as a rejected
  // file, not a silent success.
  return { status: kind === 'error' ? 'rejected' : 'ok' }
}

// One string field of a JSON response body — undefined if the body is
// not JSON, lacks the field, or holds a non-string there. The chunk
// endpoint answers with `{upload_id}` on success and `{error}` on
// refusal, and anything else is the server not answering as a chunk
// endpoint at all, which both callers handle the same way.
function jsonStringField(text: string, key: string): string | undefined {
  try {
    const parsed: unknown = JSON.parse(text)
    if (parsed && typeof parsed === 'object' && key in parsed) {
      const value = (parsed as Record<string, unknown>)[key]
      if (typeof value === 'string' && value.length > 0) return value
    }
  } catch {
    // Not JSON: the same answer as a body without the field.
  }
  return undefined
}

// Minted here, not taken from the server: a retry of chunk 0 would
// otherwise arrive with no id, the server would mint a second one, and
// the bytes staged under the first would sit orphaned while the upload
// continued elsewhere.
function newUploadId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

const DATE_FMT_MAP: Record<string, string> = {
  'mm/dd/yyyy': 'm/d/Y',
  'dd/mm/yyyy': 'd/m/Y',
  'yyyy/mm/dd': 'Y/m/d',
  'mm-dd-yyyy': 'm-d-Y',
  'dd-mm-yyyy': 'd-m-Y',
  'yyyy-mm-dd': 'Y-m-d',
  'mm.dd.yyyy': 'm.d.Y',
  'dd.mm.yyyy': 'd.m.Y',
  'yyyy.mm.dd': 'Y.m.d',
}

// Flatpickr's own month/weekday names for the interface languages that
// have them. English is Flatpickr's built-in default, so it needs no
// entry; another language is one import and one line here.
const FLATPICKR_LOCALES: Record<string, CustomLocale> = {
  de: German,
  eo: Esperanto,
}

// The Flatpickr locale for the active language, or undefined (English).
// `pt-br` falls back to `pt` should only the base language be mapped.
function flatpickrLocale(): CustomLocale | undefined {
  const lang = currentLanguage().toLowerCase()
  return FLATPICKR_LOCALES[lang] ?? FLATPICKR_LOCALES[lang.split('-')[0]]
}

// Whether a drag is carrying files, i.e. whether it is an upload
// gesture at all. Dragging selected text, an image already on the page
// or a link fires the very same events, and `types` is the only thing
// a drag reveals before it is released — dataTransfer.files stays
// empty until the drop, by design.
function dragCarriesFiles(event: DragEvent): boolean {
  const types = event.dataTransfer?.types
  return types ? Array.from(types).includes('Files') : false
}

function metaContent(name: string): string {
  const el = document.querySelector<HTMLMetaElement>(
    `meta[name="${name}"]`,
  )
  return el?.content ?? ''
}

function csrfToken(): string {
  const fromForm = document.querySelector<HTMLInputElement>(
    'input[name=csrfmiddlewaretoken]',
  )
  if (fromForm) return fromForm.value
  const cookieMatch = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/)
  return cookieMatch ? decodeURIComponent(cookieMatch[1]) : ''
}

function modalPickerOptions(input: HTMLInputElement): Partial<FlatpickrOptions> {
  const overlay = input.closest<HTMLElement>('.modal-overlay')
  if (!overlay) return {}
  bindPickerEscape(input)
  return {
    // Keep the popup inside x-trap, but outside the card's scrolling
    // container so it isn't clipped at the bottom of a long form.
    appendTo: overlay,
    position(instance) {
      const bounds = input.getBoundingClientRect()
      const calendar = instance.calendarContainer
      const above = bounds.bottom + calendar.offsetHeight + 8 > window.innerHeight
      const top = above ? bounds.top - calendar.offsetHeight - 2 : bounds.bottom + 2
      calendar.style.position = 'fixed'
      calendar.style.top = `${Math.max(8, top)}px`
      const rightEdge = document.documentElement.clientWidth - calendar.offsetWidth - 8
      calendar.style.left = `${Math.max(8, Math.min(bounds.left, rightEdge))}px`
      calendar.classList.toggle('arrowTop', !above)
      calendar.classList.toggle('arrowBottom', above)
    },
  }
}

function homeApp(): HomeAppData {
  return {
    mode: null,
    tab: 'uri',
    addUri: '',
    editAsset: null,
    previewAsset: null,
    pendingDeleteId: null,
    pendingDeleteName: '',
    uploadState: null,
    uploadProgress: 0,
    uploadFileName: '',
    uploadIndex: 0,
    uploadTotal: 0,
    pageDragActive: false,
    pageDragDepth: 0,
    selectedIds: [],
    visibleIds: { active: [], inactive: [] },
    bulkEditOpen: false,
    bulkDeleteOpen: false,

    init(this: HomeAppData & { $watch: (k: string, cb: () => void) => void }) {
      // Re-bind Flatpickr every time the edit modal opens. The
      // <template x-if> doesn't mount its children until the
      // expression is true, so defer to the next animation frame
      // (after Alpine has actually inserted the form into the DOM)
      // before querying for inputs.
      this.$watch('editAsset', () =>
        requestAnimationFrame(() => this.bindFlatpickr()),
      )
      // The bulk-edit modal reuses the same .js-flatpickr-* inputs and
      // is also gated behind an x-if, so bind on open the same way.
      this.$watch('bulkEditOpen', () =>
        requestAnimationFrame(() => this.bindFlatpickr()),
      )
    },

    bindFlatpickr() {
      if (!window.flatpickr) return
      const dateFmt =
        DATE_FMT_MAP[metaContent('anthias-date-format')] || 'm/d/Y'
      const use24 = metaContent('anthias-use-24h') === 'true'
      // Spread in only when there is one: an explicit `locale:
      // undefined` would still override Flatpickr's English default.
      const fpLocale = flatpickrLocale()
      const localeOption: Partial<FlatpickrOptions> = fpLocale
        ? { locale: fpLocale }
        : {}

      // Alpine seeds the inputs with ISO strings (start_date_local =
      // "2026-05-02T00:00", play_time_from = "09:30") because that's
      // what the server hands us. Parse the seed into a Date here and
      // hand it to Flatpickr via setDate(); leaving the raw ISO string
      // as the input value would make Flatpickr fail to parse it
      // against the user-format mask and display garbage like
      // "08/06/2027" — which then made existing assets fall out of
      // their is_active() window when the form was saved.
      const seedDateTime = (raw: string): Date | null => {
        if (!raw) return null
        const d = new Date(raw)
        return isNaN(d.getTime()) ? null : d
      }
      const seedTimeOnly = (raw: string): Date | null => {
        if (!raw) return null
        const m = raw.match(/^(\d{1,2}):(\d{2})/)
        if (!m) return null
        const d = new Date()
        d.setHours(parseInt(m[1], 10), parseInt(m[2], 10), 0, 0)
        return d
      }

      // js- prefix avoids the collision with flatpickr's own
      // .flatpickr-time internal class (max-height: 40px), which
      // otherwise capped our floating-label inputs at 40px instead
      // of the .app-floating 3.6rem height.
      document
        .querySelectorAll<HTMLInputElement>('.js-flatpickr-datetime')
        .forEach((el) => {
          const fp = (el as { _flatpickr?: { destroy: () => void } })
            ._flatpickr
          if (fp) fp.destroy()
          const seed = seedDateTime(el.value)
          const inst = window.flatpickr(el, {
            ...modalPickerOptions(el),
            ...localeOption,
            enableTime: true,
            time_24hr: use24,
            dateFormat: `${dateFmt} ${use24 ? 'H:i' : 'h:i K'}`,
            allowInput: true,
          })
          if (seed) (inst as { setDate: (d: Date, fire: boolean) => void }).setDate(seed, false)
        })
      document
        .querySelectorAll<HTMLInputElement>('.js-flatpickr-time')
        .forEach((el) => {
          const fp = (el as { _flatpickr?: { destroy: () => void } })
            ._flatpickr
          if (fp) fp.destroy()
          const seed = seedTimeOnly(el.value)
          const inst = window.flatpickr(el, {
            ...modalPickerOptions(el),
            ...localeOption,
            enableTime: true,
            noCalendar: true,
            time_24hr: use24,
            dateFormat: use24 ? 'H:i' : 'h:i K',
            allowInput: true,
          })
          if (seed) (inst as { setDate: (d: Date, fire: boolean) => void }).setDate(seed, false)
        })
    },

    openAdd() {
      this.mode = 'add'
      this.editAsset = null
      // The modal is only hidden (x-show), never torn down, so whatever
      // the last Add left behind is still sitting there on the next
      // open — the previous asset's URL in the input above all.
      // Reset the whole Add pane here rather than in closeModal(): open
      // is the one path every entry point goes through, so the form is
      // fresh however the last one ended.
      this.addUri = ''
      // Exception: an upload the operator hid with the modal still runs,
      // and its progress UI lives on the file tab. Reopening is how they
      // check on it, so go there — the tab they happened to be looking
      // at when they hid the modal (the tab strip stays clickable during
      // a batch) is not where the progress is.
      this.tab = this.uploadState ? 'file' : 'uri'
      // The Apps pane is its own component (appsTab in apps.ts), so it
      // resets itself off this event — otherwise a reopened modal is
      // still parked on the last app's filled-in config form.
      window.dispatchEvent(new CustomEvent('add-modal-open'))
    },
    openEdit(asset: AssetEdit) {
      this.mode = 'edit'
      this.editAsset = asset
    },
    openPreview(asset: AssetEdit) {
      this.previewAsset = asset
    },
    openDelete(id: string, name: string) {
      this.pendingDeleteId = id
      this.pendingDeleteName = name || ''
    },
    closeModal() {
      // Hiding the modal during an in-flight upload (Hide button, Esc,
      // backdrop click) must NOT touch the upload state. uploadFiles()
      // owns uploadState for the whole batch and clears it when the
      // last file lands; wiping it here mid-batch would disarm the
      // re-entry guard (a reopened modal could start a second batch
      // that races the first over the shared progress/index fields)
      // and tear down the progress UI while files are still uploading.
      // Only reset when nothing is in flight — by then it's a no-op
      // anyway.
      this.mode = null
      this.editAsset = null
      this.resetPageDrag()
      if (!this.uploadState) {
        this.uploadProgress = 0
        this.uploadFileName = ''
        this.uploadIndex = 0
        this.uploadTotal = 0
      }
    },
    closePreview(this: HomeAppData) {
      this.previewAsset = null
      this.resetPageDrag()
    },
    // The delete-confirm and bulk-delete overlays used to close by
    // assigning their flag inline from the template (four call sites
    // each: Escape, backdrop, the X, Cancel). They go through a method
    // so closing them clears the drag state like every other overlay —
    // an inline assignment cannot.
    closeDelete(this: HomeAppData) {
      this.pendingDeleteId = null
      this.resetPageDrag()
    },
    closeBulkDelete(this: HomeAppData) {
      this.bulkDeleteOpen = false
      this.resetPageDrag()
    },
    // Every overlay close path calls this. A drag cancelled with
    // Escape, or an overlay closed before the browser delivers the
    // matching dragleave, otherwise leaves the page believing a drag
    // is still in progress: the next Add shows its dropzone lit, and
    // the page overlay / preview-iframe shield can stay armed
    // indefinitely. A genuine ongoing drag re-arms both on the next
    // dragover, so resetting here costs nothing.
    resetPageDrag(this: HomeAppData) {
      this.pageDragActive = false
      this.pageDragDepth = 0
    },

    // --- Bulk selection (#3046) ---------------------------------------
    // selectedIds is the source of truth; row checkboxes bind their
    // :checked to isSelected() so the selection survives the table's
    // 5s HTMX swap (the swapped rows re-evaluate against this state).
    isSelected(id) {
      return this.selectedIds.includes(id)
    },
    toggleSelect(id) {
      if (this.selectedIds.includes(id)) {
        this.selectedIds = this.selectedIds.filter((x) => x !== id)
      } else {
        this.selectedIds = [...this.selectedIds, id]
      }
    },
    // Called once from each rendered table partial (x-init re-fires
    // after every swap) so Alpine always knows the ids currently on
    // screen. Both sections are passed together and pruning happens
    // once against their union — pruning per-section would drop the
    // selection for a row that moved between sections (e.g. an enabled
    // asset just disabled), because the other section's list would
    // still be stale at that moment.
    syncVisibleIds(activeIds, inactiveIds) {
      this.visibleIds.active = activeIds
      this.visibleIds.inactive = inactiveIds
      const all = new Set([...activeIds, ...inactiveIds])
      this.selectedIds = this.selectedIds.filter((id) => all.has(id))
    },
    // Build a Set for membership so these stay O(visible + selected)
    // rather than O(visible × selected) — a selection of thousands (the
    // point of bulk editing) would otherwise lag on every reactive
    // re-evaluation.
    sectionAllSelected(section) {
      const ids = this.visibleIds[section]
      if (!ids.length) return false
      const sel = new Set(this.selectedIds)
      return ids.every((id) => sel.has(id))
    },
    sectionSomeSelected(section) {
      const ids = this.visibleIds[section]
      const sel = new Set(this.selectedIds)
      const n = ids.reduce((acc, id) => acc + (sel.has(id) ? 1 : 0), 0)
      return n > 0 && n < ids.length
    },
    toggleSection(section, checked) {
      const ids = this.visibleIds[section]
      if (checked) {
        const merged = new Set([...this.selectedIds, ...ids])
        this.selectedIds = [...merged]
      } else {
        const drop = new Set(ids)
        this.selectedIds = this.selectedIds.filter((id) => !drop.has(id))
      }
    },
    clearSelection() {
      this.selectedIds = []
    },
    openBulkEdit() {
      this.bulkEditOpen = true
    },
    closeBulkEdit(this: HomeAppData) {
      this.bulkEditOpen = false
      this.resetPageDrag()
    },
    // Bridged from the bulk forms' hx-on::after-request via a global
    // window 'bulk-done' CustomEvent (hx-on runs in global scope and
    // can't reach Alpine methods — same dispatch-to-window bridge the
    // Add modal uses for 'asset-saved'). Only fires on a real success
    // (window.bulkSucceeded gates it), so a rejected edit leaves the
    // selection and modal intact. detail flags say which modal to close.
    onBulkDone(event) {
      const detail =
        (event as CustomEvent<{ closeDelete?: boolean; closeEdit?: boolean }>)
          .detail || {}
      this.clearSelection()
      if (detail.closeDelete) this.closeBulkDelete()
      if (detail.closeEdit) this.closeBulkEdit()
    },

    // Multi-file upload (issue #3045). The server's assets_upload
    // endpoint reads exactly one file per request
    // (request.FILES.get('file_upload')), so a single htmx form POST —
    // which would carry every selected file in the multipart body —
    // would still only create one asset. uploadFiles() instead uploads
    // the batch sequentially, one XHR (one file) per request. Driving
    // it from JS (instead of hx-post on the <form>) is also what makes
    // "X of N" progress and per-file failure handling possible. Mirrors
    // the pre-#2818 React behaviour added in #2778.
    async uploadFiles(input: HTMLInputElement) {
      const files = input.files ? Array.from(input.files) : []
      const form = input.form
      // Guard against re-entry: a drop/select while a batch is still
      // in flight would clobber the progress + index state.
      if (!files.length || !form || this.uploadState) {
        input.value = ''
        return
      }
      const url = form.getAttribute('action') || ''
      const csrf =
        form.querySelector<HTMLInputElement>(
          'input[name=csrfmiddlewaretoken]',
        )?.value || csrfToken()

      this.uploadTotal = files.length
      let succeeded = 0
      let failure: UploadFailure | null = null
      for (let i = 0; i < files.length; i++) {
        this.uploadIndex = i + 1
        this.uploadFileName = files[i].name
        const result = await this.uploadOne(url, csrf, files[i])
        if (result.status === 'error') {
          // Transport failure — something's wrong with the request
          // itself, so stop the batch rather than hammering on.
          failure = result.failure
          break
        }
        // 'rejected' files already surfaced their own server toast;
        // skip them and keep uploading the rest of the selection.
        if (result.status === 'ok') succeeded += 1
      }

      // Clear the input so re-selecting the same file(s) fires change
      // again, then drop the progress UI.
      input.value = ''
      this.uploadState = null
      this.uploadProgress = 0
      this.uploadFileName = ''
      this.uploadIndex = 0
      this.uploadTotal = 0

      if (failure) {
        // Every outcome that tells the operator the asset may already
        // be there — ours, and the server's own 409 — is unactionable
        // with the Add modal sitting on top of the asset list.
        const mayAlreadyExist =
          failure.kind === 'unconfirmed' ||
          (failure.kind === 'server' && failure.status === 409)
        if (mayAlreadyExist) this.mode = null
        const store = window.Alpine.store('toasts') as
          | ToastStoreLike
          | undefined
        // No time limit: an error stays until it is dismissed
        // (toast-ttl.ts), however long the message is.
        store?.push('error', uploadErrorMessage(failure))
      }
      if (succeeded > 0) {
        this.mode = null
        // The per-file responses each fan out a WebSocket refresh
        // nudge, but force one final swap so the new rows land
        // immediately even when the socket is unavailable.
        const htmx = (
          window as unknown as {
            htmx?: { trigger: (target: string, event: string) => void }
          }
        ).htmx
        htmx?.trigger('body', 'refresh-assets')
      }
    },

    // Drag-and-drop entry point. Assigns the dropped FileList to the
    // hidden <input> (so input.form / re-select still behave) and runs
    // it through the same sequential uploadFiles() batch path the
    // input's change event uses.
    dropFiles(event: DragEvent) {
      const dropped = event.dataTransfer?.files
      if (!dropped || !dropped.length || this.uploadState) return
      const input = document.getElementById(
        'add-file',
      ) as HTMLInputElement | null
      if (!input) return
      input.files = dropped
      void this.uploadFiles(input)
    },

    // --- Page-wide drag and drop --------------------------------------
    // Dropping a file anywhere on the Schedule Overview uploads it.
    // Only the dropzone inside the Add-asset modal used to take drops,
    // so the gesture everybody actually tries first — drag a video
    // straight onto the asset list — hit the browser's own default and
    // navigated the tab away to the local file, losing the page.
    //
    // The listeners are bound with Alpine's .window modifier, so this
    // is one handler set for the whole page rather than a drop target
    // per region.

    // Whether the page is listening for a drop at all. Bound by the
    // overlay as well as consulted by the drop handler, so the two
    // cannot drift: an overlay promising "drop to upload" over a modal
    // that then ignores the drop is worse than no overlay at all.
    // A batch already in flight is deliberately NOT a refusal here —
    // the drop still opens the modal onto the running upload, which is
    // the answer to "why was my file ignored". The overlay reads
    // uploadState itself and says so before the drop.
    acceptsPageDrop(this: HomeAppData) {
      // Each of these owns the screen with an overlay of its own, and a
      // file released over one is not aimed at the asset list. Opening
      // the Add modal underneath would also bury whatever the operator
      // was in the middle of.
      return (
        this.mode !== 'edit' &&
        !this.previewAsset &&
        !this.bulkEditOpen &&
        !this.bulkDeleteOpen &&
        !this.pendingDeleteId
      )
    },

    onPageDragEnter(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      // Claim the drag. A drop only fires on a target that cancelled
      // the preceding dragenter/dragover — without this the browser
      // keeps the drag for itself and opens the file.
      event.preventDefault()
      this.pageDragDepth += 1
      this.pageDragActive = true
    },

    // Fires continuously while the drag moves, so it stays free of
    // reactive writes except the one that recovers a highlight we
    // never got to raise (a dragenter swallowed by an element that
    // stopped propagation, or a drag that began off-window).
    onPageDragOver(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      event.preventDefault()
      if (!this.pageDragActive) {
        this.pageDragActive = true
        // Seed the counter as well. Re-arming with a depth of 0 leaves
        // the next enter/leave pair (the pointer crossing one table
        // row) running 0 -> 1 -> 0, which hides the overlay while the
        // file is still over the page; it would only come back on the
        // following dragover, so the highlight flickers for the rest
        // of the drag. Math.max keeps a genuine deeper nesting intact.
        this.pageDragDepth = Math.max(1, this.pageDragDepth)
      }
    },

    onPageDragLeave(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      // Floor at zero: a dragleave with no matching dragenter (the
      // recovery case above) would otherwise push the counter negative
      // and leave the overlay stuck on for the rest of the session.
      this.pageDragDepth = Math.max(0, this.pageDragDepth - 1)
      if (this.pageDragDepth === 0) this.pageDragActive = false
    },

    onPageDrop(this: HomeAppData, event: DragEvent) {
      if (!dragCarriesFiles(event)) return
      // Claimed even when the drop is refused below: whatever is on
      // screen, letting the browser navigate to the dropped file would
      // throw the page away.
      event.preventDefault()
      this.pageDragDepth = 0
      this.pageDragActive = false
      if (!this.acceptsPageDrop()) {
        // Every dragover on the page is cancelled, so the cursor has
        // been promising the operator a drop target the whole way in.
        // Refusing in silence after that reads as a file that
        // evaporated — say which way out of it.
        const store = window.Alpine?.store('toasts') as
          | ToastStoreLike
          | undefined
        store?.push('info', dropBlockedMessage())
        return
      }
      // The batch's progress UI lives in the Add modal's upload pane,
      // so open it there: a dropped file reports "File 2 of 5 · 40%"
      // exactly as a picked one does, and uploadFiles() closes the
      // modal again once the last file lands. A drop arriving while a
      // batch is already running is ignored by dropFiles(), and
      // opening the modal is what explains why — it shows the upload
      // still in flight.
      //
      // Through openAdd() only when the modal is not already up, so a
      // drop gets the same reset every other way in does (a stale URL
      // in the From-URL box, the Apps pane parked on the last config
      // form). Reopening one that is already open would wipe what the
      // operator is part-way through typing into it — the drop moves
      // them to the upload pane, and the URL they had half-entered is
      // still there when they come back.
      if (this.mode !== 'add') this.openAdd()
      this.tab = 'file'
      this.dropFiles(event)
    },

    // POST a single file and resolve an UploadResult: 'ok' on a 2xx
    // with no error toast, 'rejected' on a 2xx carrying an error toast
    // (server refused the file), 'error' on a non-2xx or transport
    // failure. Server toasts ("reading metadata…" / "Uploaded X" /
    // "Invalid file type") ride back on the HX-Trigger header — we
    // replay them here since this isn't an htmx-managed request.
    // Progress flips to "processing" once the bytes are up (the server
    // still has to write to disk + ffprobe).
    // POST one request of an upload: the whole file, or one chunk of
    // it. Resolves the raw response so the caller can decide what a
    // given status means for a chunk versus a final commit.
    sendUpload(
      this: HomeAppData,
      opts: UploadRequest,
    ): Promise<RawUploadResponse> {
      return new Promise<RawUploadResponse>((resolve) => {
        const xhr = new XMLHttpRequest()
        xhr.open('POST', opts.url)
        xhr.setRequestHeader('X-CSRFToken', opts.csrf)
        // Mark as an htmx request so assets_upload returns the table
        // partial (+ HX-Trigger toast) instead of a full-page redirect.
        xhr.setRequestHeader('HX-Request', 'true')
        if (opts.range) xhr.setRequestHeader('Content-Range', opts.range)
        if (opts.uploadId) xhr.setRequestHeader('X-Upload-Id', opts.uploadId)
        this.uploadState = 'sending'
        let bodySent = false
        // Fires once the whole request body has gone out — before any
        // response, and regardless of what comes back.
        xhr.upload.addEventListener('load', () => {
          bodySent = true
        })
        xhr.upload.addEventListener('progress', (ev) => {
          if (!ev.lengthComputable || opts.totalBytes === 0) return
          // Against the whole file, not this request: otherwise a
          // chunked upload would run 0-100% once per chunk.
          const done = opts.sentBytes + ev.loaded
          this.uploadProgress = Math.min(
            99,
            Math.round((done / opts.totalBytes) * 100),
          )
          if (done >= opts.totalBytes) this.uploadState = 'processing'
        })
        xhr.addEventListener('load', () => {
          // Not hardcoded true: a proxy enforcing a body limit answers
          // and closes while the browser is still writing, so a
          // response can arrive with the body unfinished — the one
          // case this flag exists to catch.
          resolve({
            status: xhr.status,
            text: xhr.responseText,
            trigger: xhr.getResponseHeader('HX-Trigger'),
            bodySent,
            redirect: xhr.getResponseHeader('HX-Redirect'),
          })
        })
        // No response at all (dropped connection, DNS, TLS): status is
        // 0 here, so it is not an HTTP failure.
        const failed = () =>
          resolve({
            status: 0,
            text: '',
            trigger: null,
            bodySent,
            redirect: null,
          })
        xhr.addEventListener('error', failed)
        xhr.addEventListener('abort', failed)
        const fd = new FormData()
        fd.append('csrfmiddlewaretoken', opts.csrf)
        fd.append('file_upload', opts.body, opts.filename)
        xhr.send(fd)
      })
    },

    async uploadOne(
      this: HomeAppData,
      url: string,
      csrf: string,
      file: File,
    ): Promise<UploadResult> {
      this.uploadProgress = 0
      const chunkSize = chunkSizeFromMeta(
        metaContent('anthias-upload-chunk-mb') || null,
      )

      if (!needsChunking(file.size, chunkSize)) {
        const res = await this.sendUpload({
          url,
          csrf,
          body: file,
          filename: file.name,
          sentBytes: 0,
          totalBytes: file.size,
        })
        return interpretFinalResponse(res)
      }

      const chunks = planChunks(file.size, chunkSize)
      const uploadId = newUploadId()

      // A 413 means something in front of the device refused this
      // request. On the single-shot path that is "your file is too
      // large"; here the file has already been split, so the honest
      // answer names the chunk size instead.
      const named = (result: UploadResult): UploadResult =>
        result.status === 'error' &&
        result.failure.kind === 'http' &&
        result.failure.status === 413
          ? { status: 'error', failure: { kind: 'chunk-too-large' } }
          : result

      const sendChunk = (
        chunk: Chunk,
        isFinal: boolean,
      ): Promise<RawUploadResponse> =>
        sendWithRetry(
          (opts) => this.sendUpload(opts),
          {
            url,
            csrf,
            // Re-wrapped with the file's own type: File.slice()
            // reports application/octet-stream, and the server reads
            // that type to catch an extension that lies (a HEIC
            // renamed .jpg) — without it, normalisation is skipped and
            // the asset renders blank.
            body: new Blob([file.slice(chunk.start, chunk.end + 1)], {
              type: file.type,
            }),
            filename: file.name,
            range: chunk.header,
            uploadId,
            sentBytes: chunk.start,
            totalBytes: file.size,
          },
          isFinal,
        )

      // All but the last only stage bytes; the server acknowledges
      // each with the upload id and nothing else.
      for (const chunk of chunks.slice(0, -1)) {
        const res = await sendChunk(chunk, false)
        if (res.status < 200 || res.status >= 300) {
          // The server's own wording where it gave one; the status
          // code is the fallback. No ambiguity to weigh here: a
          // staging chunk commits nothing.
          const message = jsonStringField(res.text, 'error')
          return named({
            status: 'error',
            failure: message
              ? { kind: 'server', message, status: res.status }
              : res.status === 0
                ? { kind: 'network' }
                : { kind: 'http', status: res.status },
          })
        }
        // A 200 that is not the acknowledgement is the server
        // refusing the file (wrong type, nothing uploaded) and
        // answering with the asset table and its own toast: one file
        // rejected, not a transport failure. Replay and carry on, as
        // single-shot does.
        if (jsonStringField(res.text, 'upload_id') === undefined) {
          const authFailure = followRedirect(res)
          if (authFailure) return authFailure
          // Only a rejection if the server actually said so.
          // fireToastFromHeader pushes nothing when there is no
          // HX-Trigger, so treating every unrecognised 2xx as a
          // rejection drops the file with no asset, no error and a
          // progress bar that completed — which is what a login page,
          // a captive portal or a proxy's own 200 looks like here.
          const kind = fireToastFromHeader(res.trigger)
          if (kind === null) {
            return {
              status: 'error',
              failure: { kind: 'http', status: res.status },
            }
          }
          return { status: 'rejected' }
        }
      }

      // The last carries the final byte, so it creates the asset.
      return named(
        interpretFinalResponse(await sendChunk(chunks[chunks.length - 1], true)),
      )
    },
  }
}

// Replay a server HX-Trigger toast payload through the global store
// and return its kind. htmx does this automatically for hx-* requests;
// the file-upload path uses raw XHR (see uploadFiles), so we parse it
// by hand. The returned kind lets uploadOne treat a server-side
// rejection (HTTP 200 + an error toast — e.g. invalid file type) as a
// failed file rather than a silent success.
function fireToastFromHeader(
  header: string | null,
): 'success' | 'error' | 'info' | null {
  if (!header) return null
  try {
    const parsed = JSON.parse(header) as {
      toast?: { kind?: 'success' | 'error' | 'info'; message?: string }
      'review-cta'?: unknown
    }
    // The upload path is raw XHR, so htmx never sees this header and
    // can't dispatch the `review-cta` event for us the way it does for
    // the hx-* URL/App forms. Replay it by hand so the nudge surfaces
    // after a qualifying file upload too.
    if (parsed?.['review-cta']) {
      window.dispatchEvent(new CustomEvent('review-cta'))
    }
    const toast = parsed?.toast
    if (toast?.message) {
      const store = window.Alpine.store('toasts') as ToastStoreLike | undefined
      store?.push(toast.kind || 'info', toast.message)
      return toast.kind || 'info'
    }
  } catch {
    // Header was a bare event name, not JSON, or carried no toast —
    // nothing to surface.
  }
  return null
}

// Tracks the assets that were `is_processing=true` on the previous
// render of the asset table. After every htmx swap we diff the current
// processing set against this snapshot; any asset that left the set
// (probe finished) gets a "Processing complete" toast with the
// resolved duration. Lives on `window` so the htmx event listener
// installed once at page load can reach it across re-renders.
declare global {
  interface Window {
    __anthiasProcessing?: Set<string>
  }
}

function snapshotProcessing(): Set<string> {
  const next = new Set<string>()
  document
    .querySelectorAll<HTMLTableRowElement>('tr[data-asset-id][data-processing="true"]')
    .forEach((tr) => {
      const id = tr.dataset.assetId
      if (id) next.add(id)
    })
  return next
}

function diffProcessingAndToast(prev: Set<string>): void {
  const store = window.Alpine?.store('toasts') as
    | { push: (k: 'success' | 'error' | 'info', m: string) => number }
    | undefined
  if (!store) return
  // Find rows that *were* processing last time and are no longer in
  // the processing set now. A row that's been entirely removed (e.g.
  // operator deleted it) is also dropped from the set silently — no
  // toast for that since assets_delete already fires its own.
  prev.forEach((id) => {
    const row = document.querySelector<HTMLTableRowElement>(
      `tr[data-asset-id="${CSS.escape(id)}"]`,
    )
    if (!row) return
    if (row.dataset.processing === 'true') return
    // Translators: fallback name for a video whose name is unknown.
    const name = row.dataset.name || gettext('video')
    const duration = parseInt(row.dataset.duration || '0', 10)
    const message =
      duration > 0
        ? interpolate(
            // Translators: a video finished processing; duration is e.g. "1m 30s".
            gettext('Analysed %(name)s — %(duration)s'),
            { name, duration: humanizeDuration(duration) },
          )
        : interpolate(gettext('Analysed %(name)s'), { name })
    store.push('success', message)
  })
}

// Compact unit suffixes, one msgid per shape so a translator can
// change the abbreviation and the spacing.
function humanizeDuration(total: number): string {
  const hours = Math.floor(Math.max(total, 0) / 3600)
  const minutes = Math.floor((Math.max(total, 0) % 3600) / 60)
  const seconds = Math.max(total, 0) % 60
  if (hours && minutes) {
    return interpolate(pgettext('duration', '%(hours)sh %(minutes)sm'), {
      hours,
      minutes,
    })
  }
  if (hours) return interpolate(pgettext('duration', '%(hours)sh'), { hours })
  if (minutes && seconds) {
    return interpolate(pgettext('duration', '%(minutes)sm %(seconds)ss'), {
      minutes,
      seconds,
    })
  }
  if (minutes) {
    return interpolate(pgettext('duration', '%(minutes)sm'), { minutes })
  }
  return interpolate(pgettext('duration', '%(seconds)ss'), { seconds })
}

function installProcessingToastWatcher(): void {
  if (window.__anthiasProcessing !== undefined) return
  window.__anthiasProcessing = snapshotProcessing()
  document.body.addEventListener('htmx:afterSwap', (ev) => {
    const target = (ev as CustomEvent<{ target?: Element }>).detail?.target
    if (!target) return
    if (
      !(target instanceof Element) ||
      !target.querySelector('tr[data-asset-id]')
    ) {
      return
    }
    const prev = window.__anthiasProcessing ?? new Set<string>()
    diffProcessingAndToast(prev)
    window.__anthiasProcessing = snapshotProcessing()
  })
}

type HtmxLike = { trigger: (target: string, event: string) => void }

function refreshAssets(): void {
  (window as unknown as { htmx: HtmxLike }).htmx.trigger('body', 'refresh-assets')
}

function postOrder(orderUrl: string, tbody: HTMLElement): Promise<void> {
  const ids = Array.from(tbody.children)
    .map((tr) => (tr as HTMLElement).dataset.assetId)
    .filter(Boolean)
    .join(',')
  const fd = new FormData()
  fd.append('ids', ids)
  return fetch(orderUrl, {
    method: 'POST',
    body: fd,
    headers: {
      'X-CSRFToken': csrfToken(),
      'HX-Request': 'true',
    },
  })
    .then((r) => {
      if (!r.ok) {
        console.error('reorder POST failed:', r.status, r.statusText)
      }
    })
    .catch((err) => {
      console.error('reorder POST errored:', err)
    })
}

// Vanilla pointer-events drag-to-reorder. We intentionally don't use
// SortableJS — its <tr> handling kept silently failing under what
// looked like correct configuration, and the whole library is
// overkill for "swap rows in one tbody and POST the new order".
//
// The dragged <tr> stays in place while the cursor moves; on every
// pointermove we find the row under the cursor and reinsert the
// dragged row before/after it based on which half of the row the
// cursor is over. On pointerup we POST the resulting id sequence.
function bindActiveRowsDrag(tbody: HTMLElement, orderUrl: string): void {
  if (tbody.dataset.dragBound === '1') return
  tbody.dataset.dragBound = '1'

  let dragRow: HTMLTableRowElement | null = null
  let pointerId = -1
  let moved = false

  const cleanup = (): void => {
    document.removeEventListener('pointermove', onMove)
    document.removeEventListener('pointerup', onUp)
    document.removeEventListener('pointercancel', onUp)
    if (dragRow) {
      dragRow.classList.remove('is-dragging')
      dragRow = null
    }
  }

  const onMove = (ev: PointerEvent): void => {
    if (!dragRow || ev.pointerId !== pointerId) return
    const overEl = document.elementFromPoint(ev.clientX, ev.clientY)
    const overRow = overEl?.closest('tr') as HTMLTableRowElement | null
    if (!overRow || overRow === dragRow) return
    if (overRow.parentElement !== tbody) return
    const rect = overRow.getBoundingClientRect()
    const before = ev.clientY < rect.top + rect.height / 2
    tbody.insertBefore(dragRow, before ? overRow : overRow.nextSibling)
    moved = true
  }

  const onUp = (ev: PointerEvent): void => {
    if (ev.pointerId !== pointerId) return
    const didMove = moved
    cleanup()
    if (didMove) {
      suppressClick = true
      void postOrder(orderUrl, tbody).then(refreshAssets)
    }
  }

  // A drag ends in a click on the grip, and the grip's click opens the
  // move menu. Swallow the one click that closes a real drag so it does
  // not; a press without movement still opens the menu.
  let suppressClick = false
  tbody.addEventListener(
    'click',
    (ev: MouseEvent) => {
      if (!suppressClick) return
      suppressClick = false
      if ((ev.target as HTMLElement).closest('.drag-handle')) {
        ev.preventDefault()
        ev.stopPropagation()
      }
    },
    true,
  )

  tbody.addEventListener('pointerdown', (ev: PointerEvent) => {
    if (ev.button !== 0) return
    const handle = (ev.target as HTMLElement).closest('.drag-handle')
    if (!handle) return
    const row = handle.closest('tr') as HTMLTableRowElement | null
    if (!row || row.parentElement !== tbody) return

    ev.preventDefault()
    dragRow = row
    pointerId = ev.pointerId
    moved = false
    dragRow.classList.add('is-dragging')

    document.addEventListener('pointermove', onMove)
    document.addEventListener('pointerup', onUp)
    document.addEventListener('pointercancel', onUp)
  })
}

// The non-drag paths to the same reorder. Dragging needs a pointer AND
// a path traced across the screen, so two alternatives sit beside it:
// ArrowUp / ArrowDown on a focused .drag-handle (WCAG 2.1.1), and a
// click on the handle, which opens a popover of moves (WCAG 2.5.7, one
// tap and no drag).
//
// The POST is debounced so holding an arrow key sends one request, not
// one per step, and the refresh that follows does not land halfway
// through a run of presses. The refresh replaces the whole table, so
// focus is handed back to the moved row's new handle once it lands.
let reorderFocusId: string | null = null
let reorderPending = false
let reorderRevision = 0
const tableRequestRevisions = new WeakMap<XMLHttpRequest, number>()
const REORDER_POST_DELAY_MS = 500

type Move = 'top' | 'up' | 'down' | 'bottom'

function announceReorder(row: HTMLTableRowElement, tbody: HTMLElement): void {
  const status = document.getElementById('reorder-status')
  if (!status) return
  const position = Array.from(tbody.children).indexOf(row) + 1
  // Translators: fallback name for an asset whose name is unknown.
  const name = row.dataset.name || gettext('Asset')
  status.textContent = interpolate(
    // Translators: screen-reader announcement after reordering a row.
    gettext('%(name)s moved to position %(position)s of %(total)s.'),
    { name, position, total: tbody.children.length },
  )
}

// Where `move` would put `row`, or null when it is already there.
function moveTarget(row: HTMLTableRowElement, tbody: HTMLElement, move: Move): ChildNode | null | undefined {
  switch (move) {
    case 'top':
      return row === tbody.firstElementChild ? undefined : tbody.firstElementChild
    case 'up':
      return row.previousElementSibling ?? undefined
    case 'down':
      return row.nextElementSibling ? row.nextElementSibling.nextSibling : undefined
    case 'bottom':
      return row === tbody.lastElementChild ? undefined : null
  }
}

function bindActiveRowsKeyboard(tbody: HTMLElement, orderUrl: string): void {
  if (tbody.dataset.keysBound === '1') return
  tbody.dataset.keysBound = '1'

  let timer: number | undefined
  let posting = false
  let dirty = false

  const saveOrder = async (): Promise<void> => {
    timer = undefined
    if (posting) return
    posting = true
    dirty = false
    await postOrder(orderUrl, tbody)
    posting = false
    if (dirty) {
      // Serialize saves if the operator keeps moving while a POST is
      // in flight. The last order must be the last one persisted.
      if (timer === undefined) void saveOrder()
    } else {
      // Requests started after the last key press but before this
      // commit can still carry the old order.
      reorderRevision += 1
      reorderPending = false
      refreshAssets()
    }
  }

  const moveRow = (row: HTMLTableRowElement, move: Move): void => {
    const before = moveTarget(row, tbody, move)
    if (before === undefined) return
    if (before) before.before(row)
    else tbody.append(row)
    row.querySelector<HTMLElement>('.drag-handle')?.focus()
    announceReorder(row, tbody)

    reorderFocusId = row.dataset.assetId ?? null
    reorderPending = true
    reorderRevision += 1
    dirty = true
    window.clearTimeout(timer)
    timer = window.setTimeout(() => void saveOrder(), REORDER_POST_DELAY_MS)
  }

  tbody.addEventListener('keydown', (ev: KeyboardEvent) => {
    if (ev.key !== 'ArrowUp' && ev.key !== 'ArrowDown') return
    const handle = (ev.target as HTMLElement).closest('.drag-handle')
    if (!handle) return
    const row = handle.closest('tr') as HTMLTableRowElement | null
    if (row?.parentElement !== tbody) return
    ev.preventDefault()
    moveRow(row, ev.key === 'ArrowUp' ? 'up' : 'down')
  })

  tbody.addEventListener('click', (ev: MouseEvent) => {
    const item = (ev.target as HTMLElement).closest<HTMLButtonElement>('[data-move]')
    if (!item) return
    const row = item.closest('tr') as HTMLTableRowElement | null
    if (row?.parentElement !== tbody) return
    item.closest<HTMLElement>('[popover]')?.hidePopover()
    moveRow(row, item.dataset.move as Move)
  })

  // Place the menu beside its grip and grey out the moves that would do
  // nothing. `toggle` does not bubble, hence the capture listener.
  tbody.addEventListener(
    'toggle',
    (ev: Event) => {
      const menu = ev.target as HTMLElement
      if (!menu.matches('.reorder-menu') || !menu.matches(':popover-open')) return
      const row = menu.closest('tr') as HTMLTableRowElement | null
      const handle = row?.querySelector<HTMLElement>('.drag-handle')
      if (!row || !handle) return
      const rect = handle.getBoundingClientRect()
      const top = Math.min(rect.bottom + 4, window.innerHeight - menu.offsetHeight - 8)
      menu.style.top = `${Math.max(8, top)}px`
      menu.style.left = `${rect.left}px`
      menu.querySelectorAll<HTMLButtonElement>('[data-move]').forEach((btn) => {
        btn.disabled = moveTarget(row, tbody, btn.dataset.move as Move) === undefined
      })
      menu.querySelector<HTMLButtonElement>('[data-move]:not(:disabled)')?.focus()
    },
    true,
  )
}

function restoreReorderFocus(): void {
  if (!reorderFocusId) return
  const handle = document.querySelector<HTMLElement>(
    `tr[data-asset-id="${CSS.escape(reorderFocusId)}"] .drag-handle`,
  )
  reorderFocusId = null
  handle?.focus()
}

function setupActiveRowsDrag(): void {
  const wrapper = document.getElementById('asset-table')
  if (!wrapper) return
  const orderUrl = wrapper.dataset.orderUrl
  if (!orderUrl) return
  const tbody = document.getElementById('active-rows')
  if (!tbody) return
  bindActiveRowsDrag(tbody, orderUrl)
  bindActiveRowsKeyboard(tbody, orderUrl)
}

// Plain-HTTP clipboard fallback. navigator.clipboard.writeText only
// resolves on secure origins (HTTPS or localhost); Anthias devices
// serve the dashboard over plain HTTP on the LAN by default, so
// invoking writeText() there throws "writeText is not a function" or
// rejects with SecurityError. The deprecated execCommand('copy') path
// still works from a user gesture in every browser we ship to.
function fallbackCopyToClipboard(text: string): boolean {
  const ta = document.createElement('textarea')
  ta.value = text
  // Off-screen but in the layout, so .select() works without
  // flashing the input.
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.top = '0'
  ta.style.left = '0'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  ta.setSelectionRange(0, text.length)
  let ok = false
  try {
    ok = document.execCommand('copy')
  } catch {
    ok = false
  }
  document.body.removeChild(ta)
  return ok
}
window.fallbackCopyToClipboard = fallbackCopyToClipboard

// Did a bulk request actually succeed? The bulk endpoints return 200
// even when they refuse the input (bad date, partial window, blank
// duration, "nothing to change", empty/stale selection) and just ride
// an error/info toast on the HX-Trigger header. The bulk forms call
// this from hx-on::after-request — which runs in GLOBAL scope, not
// Alpine's — so it lives on window rather than as a component method.
// True only on a 2xx whose toast is absent or kind 'success'.
function bulkSucceeded(event: Event): boolean {
  const detail = (
    event as CustomEvent<{ successful?: boolean; xhr?: XMLHttpRequest }>
  ).detail
  if (!detail?.successful || !detail.xhr) return false
  const header = detail.xhr.getResponseHeader('HX-Trigger')
  if (!header) return true
  try {
    const kind = (JSON.parse(header) as { toast?: { kind?: string } })?.toast
      ?.kind
    return kind === undefined || kind === 'success'
  } catch {
    return true
  }
}
window.bulkSucceeded = bulkSucceeded

window.homeApp = homeApp
window.appsTab = appsTab
window.appEdit = appEdit

function bootHomePage(): void {
  installProcessingToastWatcher()
  setupActiveRowsDrag()
  document.body.addEventListener('htmx:beforeRequest', (ev) => {
    const detail = (ev as CustomEvent<{ xhr: XMLHttpRequest }>).detail
    tableRequestRevisions.set(detail.xhr, reorderRevision)
  })
  document.body.addEventListener('htmx:beforeSwap', (ev) => {
    const detail = (ev as CustomEvent<{
      target: Element
      xhr: XMLHttpRequest
      shouldSwap: boolean
    }>).detail
    if (detail.target.id !== 'asset-table') return
    // Polls and WebSocket refreshes can finish during the debounce or
    // POST, or arrive late with a snapshot taken before the move. Only
    // a current response after saving may replace the table and take
    // over keyboard focus.
    if (reorderPending || tableRequestRevisions.get(detail.xhr) !== reorderRevision) {
      detail.shouldSwap = false
    }
  })
  document.body.addEventListener('htmx:afterSwap', (ev) => {
    const target = (ev as CustomEvent<{ target?: Element }>).detail?.target
    if (!target) return
    if (target instanceof Element && target.querySelector('#active-rows')) {
      setupActiveRowsDrag()
      restoreReorderFocus()
    }
  })
}

// Mirrors the vendor.ts pattern: subscribe to BOTH DOMContentLoaded
// and load so a dynamically-injected bundle (readyState already
// 'interactive', DCL already fired) still boots via the load event.
// The `booted` guard de-dupes the normal-load case where both fire.
let booted = false
function bootOnce(): void {
  if (booted) return
  booted = true
  bootHomePage()
}

if (document.readyState === 'complete') {
  bootOnce()
} else {
  document.addEventListener('DOMContentLoaded', bootOnce, { once: true })
  window.addEventListener('load', bootOnce, { once: true })
}
