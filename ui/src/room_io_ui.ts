/**
 * Room export and import (plan 5E over the 5A/5E actions).
 *
 * Export downloads the document in chunks (`export_room_chunk`; app tool results are capped at 1 MiB), joins the
 * bytes, verifies the SHA-256 the server reported, and saves the file (MCP host: `ui/download-file`; HTTP mode:
 * a Blob link). Import reads a local JSON file and sends it as one `import_room` request (requests are not
 * capped like results; the server enforces its 8 MiB limit) and opens the new, quarantined room. Server
 * validation errors arrive localized in the stored locale and are shown as they are.
 */
import { t } from './i18n';
import { app, H, S, setStatusError } from './state';
import type { ExportChunk } from './types';
import { showToast } from './utils';

/** Largest chunk the server accepts (`room_io.MAX_CHUNK_BYTES`). */
export const EXPORT_CHUNK_BYTES = 512 * 1024;
/** `room_io.MAX_DOCUMENT_BYTES`: refused locally before reading a larger file. */
export const IMPORT_MAX_BYTES = 8 * 1024 * 1024;

export type ExportFailure = 'changed' | 'sequence' | 'hash' | 'verify';

export class ExportAssemblyError extends Error {
  constructor(readonly reason: ExportFailure) {
    super(reason);
  }
}

export function base64ToBytes(b64: string): Uint8Array<ArrayBuffer> {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function bytesToBase64(bytes: Uint8Array): string {
  let out = '';
  for (let i = 0; i < bytes.length; i += 0x6000) {
    out += btoa(String.fromCharCode(...bytes.subarray(i, i + 0x6000)));
  }
  return out;
}

async function sha256Hex(bytes: Uint8Array<ArrayBuffer>): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  // Without WebCrypto the download cannot be verified: fail closed instead of saving unchecked bytes.
  if (!subtle?.digest) throw new ExportAssemblyError('verify');
  const digest = await subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
}

/**
 * Fetches every chunk through `fetchChunk(offset, exportedAt)` and returns the verified document bytes.
 * Every chunk must name the first chunk's hash and size (else the room changed in between) and continue
 * exactly where the previous one ended; the joined bytes must hash to that SHA-256.
 */
export async function assembleExport(
  fetchChunk: (offset: number, exportedAt?: number) => Promise<ExportChunk>,
  onProgress?: (done: number, total: number) => void,
): Promise<{ bytes: Uint8Array<ArrayBuffer>; filename: string }> {
  const first = await fetchChunk(0);
  const total = first.total_bytes;
  const bytes = new Uint8Array(total);
  let chunk = first;
  let done = 0;
  for (;;) {
    if (chunk.sha256 !== first.sha256 || chunk.total_bytes !== total) throw new ExportAssemblyError('changed');
    const part = base64ToBytes(chunk.chunk_base64);
    if (chunk.byte_offset !== done || part.length !== chunk.chunk_length || done + part.length > total) {
      throw new ExportAssemblyError('sequence');
    }
    bytes.set(part, done);
    done += part.length;
    onProgress?.(done, total);
    if (chunk.next_offset === null || chunk.next_offset === undefined) break;
    if (chunk.next_offset !== done) throw new ExportAssemblyError('sequence');
    chunk = await fetchChunk(done, first.exported_at);
  }
  if (done !== total) throw new ExportAssemblyError('sequence');
  if ((await sha256Hex(bytes)) !== first.sha256) throw new ExportAssemblyError('hash');
  return { bytes, filename: first.filename };
}

const FAILURE_KEYS = {
  changed: 'roomio.changedDuringExport',
  sequence: 'roomio.hashMismatch',
  hash: 'roomio.hashMismatch',
  verify: 'roomio.verifyUnavailable',
} as const;

async function saveFile(bytes: Uint8Array<ArrayBuffer>, filename: string): Promise<void> {
  if (S.transportMode === 'mcp') {
    // The MCP Apps sandbox has no `allow-downloads`; only the host can save a file.
    if (!app.getHostCapabilities()?.downloadFile) throw new Error(t('roomio.downloadUnsupported'));
    const result = await app.downloadFile({
      contents: [{ type: 'resource', resource: { uri: `file:///${filename}`, mimeType: 'application/json', blob: bytesToBase64(bytes) } }],
    });
    // Refused or cancelled by the host (a thrown request error reaches the caller as it is): nothing was saved.
    if (result?.isError) throw new Error(t('roomio.downloadRefused'));
    return;
  }
  const url = URL.createObjectURL(new Blob([bytes], { type: 'application/json' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.rel = 'noopener';
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

let exporting = false;
/** Progress and result of one export/import share one toast line (updated in place, not stacked). */
const TOAST_KEY = 'roomio';

export async function exportRoom(roomId: string, includeHistory = true): Promise<void> {
  if (exporting) return;
  exporting = true;
  showToast(t('roomio.exporting', { percent: 0 }), TOAST_KEY);
  try {
    const { bytes, filename } = await assembleExport(
      (offset, exportedAt) => H.dispatch({
        action: 'export_room_chunk',
        room_id: roomId,
        byte_offset: offset,
        chunk_bytes: EXPORT_CHUNK_BYTES,
        ...(exportedAt !== undefined ? { exported_at: exportedAt } : {}),
        ...(includeHistory ? {} : { include_history: false }),
      }) as Promise<ExportChunk>,
      (done, total) => showToast(t('roomio.exporting', { percent: Math.floor((done * 100) / Math.max(1, total)) }), TOAST_KEY),
    );
    await saveFile(bytes, filename);
    showToast(t('roomio.exported', { kib: Math.ceil(bytes.length / 1024) }), TOAST_KEY);
  } catch (err: any) {
    setStatusError(err instanceof ExportAssemblyError ? t(FAILURE_KEYS[err.reason]) : String(err?.message || err), 'action');
  } finally {
    exporting = false;
  }
}

/** Reads `file` and imports it as a new room; the reply's snapshot switches to that room. */
export async function importRoomFile(file: File): Promise<void> {
  if (file.size > IMPORT_MAX_BYTES) {
    setStatusError(t('roomio.fileTooLarge', { mib: IMPORT_MAX_BYTES / (1024 * 1024) }), 'action');
    return;
  }
  showToast(t('roomio.importing'), TOAST_KEY);
  try {
    await H.dispatch({ action: 'import_room', document: await file.text() });
    showToast(t('roomio.imported'), TOAST_KEY);
  } catch (err: any) {
    setStatusError(String(err?.message || err), 'action');
  }
}

/** Opens the file picker for an import (one hidden input, created on demand). */
export function pickImportFile(): void {
  const input = document.createElement('input');
  input.type = 'file';
  input.accept = '.json,application/json';
  input.style.display = 'none';
  input.onchange = () => {
    const file = input.files?.[0];
    input.remove();
    if (file) void importRoomFile(file);
  };
  document.body.appendChild(input);
  input.click();
}
