import { useRef, useState } from 'react';
import * as api from '../api';
import { useI18n } from '../i18n';

export default function PackageSection({ onImported }: { onImported?: () => void }) {
  const { t } = useI18n();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [includeVectors, setIncludeVectors] = useState(true);
  const [includeMedia, setIncludeMedia] = useState(false);
  const [busy, setBusy] = useState<'export' | 'validate' | 'import' | null>(null);
  const [validatedFile, setValidatedFile] = useState<File | null>(null);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  const handleExport = async () => {
    setBusy('export');
    setMessage('');
    setError('');
    try {
      const { blob, filename } = await api.exportKnowledgePackage({
        include_vectors: includeVectors,
        include_media: includeMedia,
      });
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = filename;
      anchor.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setMessage(`${filename} · ${(blob.size / (1024 * 1024)).toFixed(1)} MB`);
    } catch (err) {
      console.warn('Package export failed:', err);
      setError(t('operationFailed'));
    } finally {
      setBusy(null);
    }
  };

  const handleFile = async (file: File) => {
    setBusy('validate');
    setValidatedFile(null);
    setMessage('');
    setError('');
    try {
      const validation = await api.validateKnowledgePackage(file);
      if (!validation.ok) {
        setError(t('packageValidateFailed', {
          reason: validation.errors.join(' · ').slice(0, 200) || t('operationFailed'),
        }));
        return;
      }
      setValidatedFile(file);
    } catch (err) {
      console.warn('Package validation failed:', err);
      setError(t('operationFailed'));
    } finally {
      setBusy(null);
      if (fileRef.current) fileRef.current.value = '';
    }
  };

  const handleImport = async (file: File) => {
    setBusy('import');
    setMessage('');
    setError('');
    try {
      const result = await api.importKnowledgePackage(file);
      const done = t('packageImportDone', {
        items: result.content_items, vectors: result.vectors_imported,
      });
      setMessage(result.vector_mode === 'reuse' ? done : `${done} · ${t('packageImportRebuild')}`);
      setValidatedFile(null);
      onImported?.();
    } catch (err) {
      console.warn('Package import failed:', err);
      setError(t('operationFailed'));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="rounded-xl border border-[var(--color-border)] p-4 bg-white/60 space-y-3">
      <div>
        <div className="flex items-center gap-2">
          <span className="text-base" aria-hidden="true">📦</span>
          <span className="text-sm font-bold text-[var(--color-ink)]">{t('packageTitle')}</span>
        </div>
        <p className="mt-1 text-xs text-[var(--color-ink-muted)] leading-relaxed">{t('packageDesc')}</p>
      </div>

      <div className="flex flex-col gap-1.5 text-xs text-[var(--color-ink-soft)]">
        <label className="flex items-center gap-2 cursor-pointer">
          <input
            type="checkbox"
            checked={includeVectors}
            disabled={busy !== null}
            onChange={(event) => setIncludeVectors(event.target.checked)}
            className="accent-accent"
          />
          <span>{t('packageIncludeVectors')}</span>
        </label>
        <label className="flex items-center gap-2 cursor-pointer">
          <input
            type="checkbox"
            checked={includeMedia}
            disabled={busy !== null}
            onChange={(event) => setIncludeMedia(event.target.checked)}
            className="accent-accent"
          />
          <span>{t('packageIncludeMedia')}</span>
        </label>
      </div>

      <div className="flex items-center gap-2">
        <button
          type="button"
          onClick={() => void handleExport()}
          disabled={busy !== null}
          className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-accent text-white hover:opacity-90 disabled:opacity-50 cursor-pointer"
        >
          {busy === 'export' ? '…' : t('packageExport')}
        </button>
        <button
          type="button"
          onClick={() => fileRef.current?.click()}
          disabled={busy !== null}
          className="px-3 py-1.5 rounded-lg text-xs font-semibold border border-[var(--color-border)] hover:bg-black/5 disabled:opacity-50 cursor-pointer"
        >
          {busy === 'validate' ? '…' : t('packageChooseFile')}
        </button>
        <input
          ref={fileRef}
          type="file"
          accept=".akasha,application/zip"
          className="hidden"
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) void handleFile(file);
          }}
        />
      </div>

      {validatedFile && (
        <div className="space-y-2">
          <p role="status" className="text-xs text-[var(--color-ink)] break-words">
            {t('packageValidateOk')} · {validatedFile.name}
          </p>
          <div className="flex gap-2 text-xs">
            <button type="button" onClick={() => void handleImport(validatedFile)} disabled={busy !== null}
              className="rounded-lg px-3 py-1.5 bg-accent text-white disabled:opacity-50">
              {busy === 'import' ? '…' : t('packageImport')}
            </button>
            <button type="button" onClick={() => { setValidatedFile(null); setError(''); }} disabled={busy !== null}
              className="rounded-lg px-3 py-1.5 border border-[var(--color-border)] disabled:opacity-50">
              {t('cancel')}
            </button>
          </div>
        </div>
      )}
      {message && <p role="status" className="text-xs text-green-700 break-words">{message}</p>}
      {error && <p role="alert" className="text-xs text-red-500 break-words">{error}</p>}
    </div>
  );
}
