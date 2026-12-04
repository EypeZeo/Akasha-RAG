import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, waitFor, cleanup } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nProvider, TRANSLATIONS } from '../i18n';
import * as api from '../api';
import ArchiveSettingsSection from './ArchiveSettingsSection';
import PackageSection from './PackageSection';

vi.mock('../api');
afterEach(cleanup);

const en = TRANSLATIONS.en;

function renderSection(node: React.ReactNode) {
  return render(<I18nProvider>{node}</I18nProvider>);
}

describe('ArchiveSettingsSection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getArchiveSettings).mockResolvedValue({
      success: true,
      enabled: true,
      max_height: 1080,
      quota_gb: 20,
      usage: { asset_count: 3, total_bytes: 3 * 1024 ** 3, quota_bytes: 20 * 1024 ** 3, over_quota: false },
    });
    vi.mocked(api.updateArchiveSettings).mockResolvedValue({
      success: true, enabled: false, max_height: 1080, quota_gb: 20,
    });
    vi.mocked(api.cleanupArchive).mockResolvedValue({ success: true, deleted: 2, freed_bytes: 2048 });
  });

  it('shows usage and toggles the archive switch through the API', async () => {
    renderSection(<ArchiveSettingsSection />);

    await waitFor(() => expect(screen.getByText(en.archiveTitle)).toBeTruthy());
    expect(screen.getByText(/3\.00 GB/)).toBeTruthy();

    await userEvent.click(screen.getByRole('checkbox'));

    await waitFor(() => expect(api.updateArchiveSettings).toHaveBeenCalledWith({ enabled: false }));
  });

  it('runs LRU cleanup and reports what was freed', async () => {
    renderSection(<ArchiveSettingsSection />);
    await waitFor(() => expect(screen.getByText(en.archiveCleanup)).toBeTruthy());

    await userEvent.click(screen.getByText(en.archiveCleanup));

    await waitFor(() => expect(api.cleanupArchive).toHaveBeenCalledTimes(1));
    expect(await screen.findByText(/Removed 2 files/)).toBeTruthy();
  });

  it('keeps the section usable when the settings endpoint fails', async () => {
    vi.mocked(api.getArchiveSettings).mockRejectedValue(new Error('boom'));
    renderSection(<ArchiveSettingsSection />);
    await waitFor(() => expect(screen.getByText(en.operationFailed)).toBeTruthy());
  });
});

describe('PackageSection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('exports with the chosen flags and downloads the blob', async () => {
    const blob = new Blob([new Uint8Array([1, 2, 3])], { type: 'application/zip' });
    vi.mocked(api.exportKnowledgePackage).mockResolvedValue({ blob, filename: 'test.akasha' });
    const createObjectURL = vi.fn(() => 'blob:fake');
    const revokeObjectURL = vi.fn();
    Object.assign(URL, { createObjectURL, revokeObjectURL });

    renderSection(<PackageSection />);
    await userEvent.click(screen.getByText(en.packageExport));

    await waitFor(() => expect(api.exportKnowledgePackage).toHaveBeenCalledWith({
      include_vectors: true, include_media: false,
    }));
    await waitFor(() => expect(screen.getByText(/test\.akasha/)).toBeTruthy());
  });

  it('validates before importing and refuses a bad package', async () => {
    vi.mocked(api.validateKnowledgePackage).mockResolvedValue({
      success: false, ok: false, errors: ['校验失败（内容被修改）：db/items.jsonl'],
      warnings: [], counts: {}, vector_mode: 'rebuild', platforms: [],
    });
    const { container } = renderSection(<PackageSection />);
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;
    const file = new File([new Uint8Array([1])], 'bad.akasha', { type: 'application/zip' });

    await userEvent.upload(input, file);

    await waitFor(() => expect(api.validateKnowledgePackage).toHaveBeenCalledTimes(1));
    expect(api.importKnowledgePackage).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByText(new RegExp(en.packageValidateFailed.slice(0, 6)))).toBeTruthy());
  });

  it('imports a validated package and reports counts', async () => {
    vi.mocked(api.validateKnowledgePackage).mockResolvedValue({
      success: true, ok: true, errors: [], warnings: [], counts: { content_items: 2 },
      vector_mode: 'reuse', platforms: ['youtube'],
    });
    vi.mocked(api.importKnowledgePackage).mockResolvedValue({
      success: true, content_items: 2, collections: 1, parts: 2,
      vectors_imported: 5, vector_mode: 'reuse', warnings: [],
    });
    const onImported = vi.fn();
    const { container } = renderSection(<PackageSection onImported={onImported} />);
    const input = container.querySelector('input[type="file"]') as HTMLInputElement;

    await userEvent.upload(input, new File([new Uint8Array([1])], 'ok.akasha'));
    expect(await screen.findByRole('button', { name: en.packageImport })).toBeEnabled();
    expect(api.importKnowledgePackage).not.toHaveBeenCalled();
    expect(screen.getByText(/ok\.akasha/)).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: en.cancel }));
    expect(screen.queryByRole('button', { name: en.packageImport })).toBeNull();
    expect(api.importKnowledgePackage).not.toHaveBeenCalled();

    await userEvent.upload(input, new File([new Uint8Array([1])], 'ok.akasha'));
    await userEvent.click(await screen.findByRole('button', { name: en.packageImport }));

    await waitFor(() => expect(api.importKnowledgePackage).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText(/Import complete: 2 items, 5 vectors/)).toBeTruthy());
    expect(onImported).toHaveBeenCalledTimes(1);
  });
});
