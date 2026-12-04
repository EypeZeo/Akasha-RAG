import { useCallback, useEffect, useState } from 'react';
import * as api from '../api';
import { useI18n } from '../i18n';

/**
 * 媒体归档设置（P4）。
 *
 * 三个值都**存后端**（`/api/settings/archive`），不在前端内存里——否则重启应用
 * 就回到默认值，而"关掉归档"是一个用户明确做过的决定。
 */
export default function ArchiveSettingsSection() {
  const { t } = useI18n();
  const [settings, setSettings] = useState<api.ArchiveSettings | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [cleaning, setCleaning] = useState(false);
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    try {
      const result = await api.getArchiveSettings();
      setSettings(result);
      setError('');
    } catch (err) {
      console.warn('Load archive settings failed:', err);
      setError(t('operationFailed'));
    } finally {
      setLoading(false);
    }
  }, [t]);

  useEffect(() => { void load(); }, [load]);

  const save = async (patch: { enabled?: boolean; max_height?: number; quota_gb?: number }) => {
    setSaving(true);
    setMessage('');
    try {
      const result = await api.updateArchiveSettings(patch);
      setSettings(result);
      setError('');
    } catch (err) {
      console.warn('Update archive settings failed:', err);
      setError(t('operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  const cleanup = async () => {
    setCleaning(true);
    setMessage('');
    try {
      const result = await api.cleanupArchive();
      const freedMb = ((result.freed_bytes || 0) / (1024 * 1024)).toFixed(1);
      setMessage(t('archiveCleanupDone', { count: result.deleted || 0, size: `${freedMb} MB` }));
      await load();
    } catch (err) {
      console.warn('Archive cleanup failed:', err);
      setError(t('operationFailed'));
    } finally {
      setCleaning(false);
    }
  };

  if (loading) {
    return <div className="rounded-xl border border-[var(--color-border)] p-4 bg-white/60 text-xs text-[var(--color-ink-muted)]">…</div>;
  }
  if (!settings) {
    return (
      <div className="rounded-xl border border-[var(--color-border)] p-4 bg-white/60 text-xs text-red-500">
        {error || t('operationFailed')}
      </div>
    );
  }

  const usage = settings.usage || {};
  const usedGb = ((usage.total_bytes || 0) / (1024 ** 3)).toFixed(2);
  const quotaBytes = usage.quota_bytes || Math.round(settings.quota_gb * 1024 ** 3);
  const usedLabel = t('archiveUsage', {
    used: `${usedGb} GB`,
    quota: `${(quotaBytes / (1024 ** 3)).toFixed(0)} GB`,
    count: usage.asset_count || 0,
  });

  return (
    <div className="rounded-xl border border-[var(--color-border)] p-4 bg-white/60 space-y-3">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-base" aria-hidden="true">🎞️</span>
            <span className="text-sm font-bold text-[var(--color-ink)]">{t('archiveTitle')}</span>
          </div>
          <p className="mt-1 text-xs text-[var(--color-ink-muted)] leading-relaxed">{t('archiveDesc')}</p>
        </div>
        <label className="flex items-center gap-2 shrink-0 cursor-pointer">
          <input
            type="checkbox"
            checked={settings.enabled}
            disabled={saving}
            onChange={(event) => void save({ enabled: event.target.checked })}
            className="accent-accent"
          />
          <span className="text-xs text-[var(--color-ink-soft)]">{t('archiveEnabled')}</span>
        </label>
      </div>

      {settings.enabled ? (
        <>
          <div className="grid grid-cols-2 gap-3">
            <label className="flex flex-col gap-1 text-xs text-[var(--color-ink-soft)]">
              <span>{t('archiveMaxHeight')}</span>
              <select
                value={settings.max_height}
                disabled={saving}
                onChange={(event) => void save({ max_height: Number(event.target.value) })}
                className="px-2 py-1.5 rounded-lg border border-[var(--color-border)] bg-white cursor-pointer"
              >
                {[480, 720, 1080, 1440, 2160].map((height) => (
                  <option key={height} value={height}>{height}p</option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-1 text-xs text-[var(--color-ink-soft)]">
              <span>{t('archiveQuota')}</span>
              <input
                type="number"
                min={1}
                max={2048}
                defaultValue={settings.quota_gb}
                disabled={saving}
                onBlur={(event) => {
                  const value = Number(event.target.value);
                  if (Number.isFinite(value) && value >= 1 && value !== settings.quota_gb) {
                    void save({ quota_gb: value });
                  }
                }}
                className="px-2 py-1.5 rounded-lg border border-[var(--color-border)] bg-white"
              />
            </label>
          </div>
          <div className="flex items-center justify-between gap-3">
            <span className="text-xs text-[var(--color-ink-muted)]">{usedLabel}</span>
            <button
              type="button"
              onClick={() => void cleanup()}
              disabled={cleaning || saving}
              className="px-3 py-1 text-xs font-medium rounded-lg border border-[var(--color-border)] hover:bg-black/5 disabled:opacity-50 cursor-pointer"
            >
              {cleaning ? '…' : t('archiveCleanup')}
            </button>
          </div>
        </>
      ) : (
        <p className="text-xs text-[var(--color-ink-muted)]">{t('archiveDisabledHint')}</p>
      )}

      {message && <p className="text-xs text-green-700">{message}</p>}
      {error && <p className="text-xs text-red-500">{error}</p>}
      {usage.over_quota && <p className="text-xs text-amber">{t('archiveCleanup')} →</p>}
    </div>
  );
}
